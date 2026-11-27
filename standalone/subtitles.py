"""独立版外挂字幕智能补全模块：识别纯生肉/无字幕 .strm，从迅雷字幕库等纯 HTTP 源检索匹配中文 .ass/.srt 并落盘。"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

from anime115.anime_names import Show, parse_episode, title_matches  # noqa: E402

log = logging.getLogger("anime115.subtitles")

SUBTITLE_EXTS = {".ass", ".srt", ".ssa", ".vtt"}

# 明确自带中文字幕（内封软字幕或内嵌硬字幕）的关键词，命中时默认不叠加外挂字幕以免双字幕重叠
_HAS_CHINESE_SUB_RE = re.compile(
    r"(?:"
    r"简[繁日英]*|繁[简日英]*|双语|中[文字]?幕|内封|内嵌|外挂|"
    r"\b(?:chs|cht|gb|big5|gb_cn|sc_tc|sc|tc|zh-hans|zh-hant|baha|b-global)\b|"
    r"\[(?:ani|lolihouse|sweetsub|comicat|nekomoe|ktxp|lilith-raws|skymoon-raws|喵萌|幻樱|极影|动漫国|悠哈|绿茶|百冬)"
    r")",
    re.IGNORECASE,
)

# 明确属于生肉/BDRip无字压制/无字幕源的关键词
_RAW_HINT_RE = re.compile(
    r"(?:\b(?:vcb-studio|snow-raws|dbd-raws|moozzi2|reinforce|ank-raws|beatrice-raws|lowpower-raws|magicstar|raws?|bdrip|abema|at-x)\b)",
    re.IGNORECASE,
)

_CHINESE_LANG_HINTS = ("简", "繁", "中", "chs", "cht", "chi", "zho", "zh", "双语")
_SIMPLIFIED_HINTS = ("简", "chs", "sc", "gb", "zh-hans", "zh-cn", "jpsc", "简繁", "简日")
_TRADITIONAL_HINTS = ("繁", "cht", "tc", "big5", "zh-hant", "zh-tw", "jptc")


def has_local_subtitle(strm_path: Path) -> bool:
    """检查 .strm 同目录下是否已存在同主干的外挂字幕文件。"""
    stem = strm_path.stem
    try:
        for p in strm_path.parent.iterdir():
            if p.is_file() and p.suffix.lower() in SUBTITLE_EXTS and p.name.startswith(stem):
                if p.stat().st_size > 0:
                    return True
    except OSError:
        return False
    return False


def needs_external_subtitle(strm_path: Path, force: bool = False) -> bool:
    """判断一集 .strm 是否需要补全外挂字幕（默认跳过已有本地字幕及明确带中字的片源）。"""
    if has_local_subtitle(strm_path):
        return False
    if force:
        return True
    name = strm_path.name
    if _HAS_CHINESE_SUB_RE.search(name):
        return False
    return bool(_RAW_HINT_RE.search(name))


def _strip_year(name: str) -> str:
    return re.sub(r"\s*\(\d{4}\)\s*$", "", (name or "").strip()).strip()


def _parse_show_season_episode(strm_path: Path) -> tuple[str, int, int]:
    """从 `剧名 (年份)/Season XX/剧名 - S01E05 - 原名.strm` 提取剧名、季号、集号。"""
    season_dir = strm_path.parent.name
    m_season = re.match(r"^Season\s*(\d+)$", season_dir, re.IGNORECASE)
    season = int(m_season.group(1)) if m_season else 0
    show_name = _strip_year(strm_path.parent.parent.name if m_season else strm_path.parent.name)

    parsed = parse_episode(strm_path.stem)
    ep = parsed[1] if parsed else 0
    if not season and parsed and parsed[0]:
        season = parsed[0]
    # 有些 BDRip 原文件名带总集数（如 Oshi no Ko 2023 S01E26），优先保留标准 SxxExx 前缀里的季/集
    m_prefix = re.search(r"\bS(\d{1,2})E(\d{1,4})\b", strm_path.stem, re.IGNORECASE)
    if m_prefix:
        season = season or int(m_prefix.group(1))
        ep = int(m_prefix.group(2))
    return show_name, season, ep


def _extract_raw_episode_hints(stem: str) -> list[int]:
    """提取原片名中可能存在的绝对集号（如 S01E26 / - 26 / [26]），兼容跨季总集数匹配。"""
    hints: list[int] = []
    for m in re.finditer(r"\bS\d{1,2}E(\d{1,4})\b|\[(\d{2,3})(?:v\d)?\]|\s-\s(\d{2,3})\b", stem, re.IGNORECASE):
        val = next((g for g in m.groups() if g), None)
        if val:
            num = int(val)
            if 0 < num < 2000 and num not in hints:
                hints.append(num)
    return hints


def score_subtitle_candidate(
    item: dict[str, Any],
    show_name: str,
    episodes: list[int],
    season: int = 0,
    aliases: tuple[str, ...] = (),
    duration_ms: int = 0,
) -> tuple[int, str]:
    """对迅雷字幕候选条目进行严格防错配打分，返回 (分数, 原因)；分数 < 0 表示拒绝。"""
    ext = str(item.get("ext") or "").strip().lower().lstrip(".")
    if not ext:
        ext = Path(str(item.get("name") or "")).suffix.lower().lstrip(".")
    if ext not in {"ass", "srt", "ssa"}:
        return -1, "非文本字幕格式"

    url = str(item.get("url") or "").strip()
    if not url.startswith("http"):
        return -1, "缺少下载地址"

    sub_name = str(item.get("name") or "").strip()
    langs = " ".join(str(x) for x in (item.get("languages") or []))
    combined_lang = f"{langs} {sub_name}".lower()

    has_zh = any(h in combined_lang for h in _CHINESE_LANG_HINTS)
    if not has_zh:
        return -1, "无中文语言标记"

    # 集号强校验（防止第 1 集下成第 12 集）
    parsed_sub = parse_episode(sub_name)
    matched_ep_num = 0
    if episodes:
        if parsed_sub and parsed_sub[1] > 0:
            if parsed_sub[1] in episodes:
                matched_ep_num = parsed_sub[1]
        else:
            for ep in episodes:
                if ep > 0 and re.search(rf"(?<![0-9]){ep:02d}(?![0-9])|(?<![0-9]){ep}(?![0-9])", sub_name):
                    matched_ep_num = ep
                    break
        if matched_ep_num <= 0:
            return -1, "集号不匹配"

    # 多季番剧防串季校验：第 2 季及以后，若命中了季内小集号（<=14），字幕名必须带有对应季标识（除非命中绝对总集号）
    sub_season = parsed_sub[0] if parsed_sub else 0
    if season >= 2 and matched_ep_num <= 14:
        if sub_season and sub_season != season:
            return -1, f"季号不匹配(需S{season})"
        if not sub_season:
            season_ok = bool(
                re.search(
                    rf"(?:\bS0?{season}\b|Season\s*0?{season}\b|第\s*0?{season}\s*[季期部]|{season}nd|{season}rd|{season}th)",
                    sub_name,
                    re.IGNORECASE,
                )
            )
            if not season_ok:
                return -1, f"缺少第{season}季标记，防误配第1季"

    # 剧名/别名匹配校验（复用 anime_names.title_matches）
    if show_name and not title_matches(sub_name, Show(keyword=show_name, aliases=list(aliases))):
        return -1, "剧名不匹配"

    # 时长校验（若 Emby 已知正片时长，误差超过 120 秒拒绝）
    cand_dur = int(item.get("duration") or 0)
    if duration_ms > 60_000 and cand_dur > 60_000:
        if abs(duration_ms - cand_dur) > 120_000:
            return -1, "时长不匹配"

    score = 50
    if ext == "ass":
        score += 20
    if any(h in combined_lang for h in _SIMPLIFIED_HINTS):
        score += 30
    elif any(h in combined_lang for h in _TRADITIONAL_HINTS):
        score += 10
    if "双语" in combined_lang or "日语" in combined_lang:
        score += 8
    if sub_season == season and season > 0:
        score += 10
    score += min(int(item.get("score") or 0), 20)
    return score, "ok"


def _decode_subtitle_bytes(raw: bytes) -> bytes:
    """尽量将字幕内容规范化为 UTF-8（带 BOM 以兼容 Windows/Emby），拒绝 HTML 错误页。"""
    if not raw or len(raw) < 32:
        raise ValueError("字幕内容为空或过短")
    head = raw[:200].lstrip().lower()
    if head.startswith(b"<!doctype") or head.startswith(b"<html"):
        raise ValueError("返回内容为 HTML 而非字幕文件")
    for enc in ("utf-8-sig", "utf-8", "utf-16", "gb18030", "big5"):
        try:
            text = raw.decode(enc)
            if not text.strip():
                continue
            return ("\ufeff" + text.lstrip("\ufeff")).encode("utf-8")
        except UnicodeDecodeError:
            continue
    return raw


class SubtitleBackfiller:
    """独立版外挂字幕自动检索与落盘器。"""

    XUNLEI_API = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"

    def __init__(self, proxy: str = "", timeout: float = 12.0, gap_seconds: float = 0.15) -> None:
        self.proxy = (proxy or "").strip() or None
        self.timeout = timeout
        self.gap_seconds = gap_seconds
        self.http = httpx.Client(
            proxy=self.proxy,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        self._query_cache: dict[str, list[dict[str, Any]]] = {}

    def close(self) -> None:
        try:
            self.http.close()
        except Exception:
            pass

    def search_xunlei(self, query: str) -> list[dict[str, Any]]:
        key = (query or "").strip()
        if not key:
            return []
        if key in self._query_cache:
            return self._query_cache[key]
        try:
            resp = self.http.get(self.XUNLEI_API, params={"name": key})
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("data") or []
            if not isinstance(items, list):
                items = []
        except Exception as exc:
            log.debug("迅雷字幕查询失败 (%s): %s", key, exc)
            items = []
        self._query_cache[key] = items
        if self.gap_seconds > 0:
            time.sleep(self.gap_seconds)
        return items

    def pick_best_subtitle(
        self,
        show_name: str,
        season: int,
        episode: int,
        strm_stem: str,
        aliases: tuple[str, ...] = (),
        duration_ms: int = 0,
    ) -> tuple[dict[str, Any] | None, str]:
        ep_hints = _extract_raw_episode_hints(strm_stem)
        if episode > 0 and episode not in ep_hints:
            ep_hints.append(episode)
        # 若原文件名含大于季内集号的绝对集号（如 S03E01 -> S01E25），优先保留绝对集号避免误命中第1季
        abs_eps = [e for e in ep_hints if season >= 2 and e > episode + 5]
        if abs_eps:
            ep_hints = abs_eps

        queries: list[str] = []
        raw_part = re.sub(r"^.*?\s-\sS\d{1,2}E\d{1,4}\s-\s", "", strm_stem).strip()
        extra_aliases = list(aliases)
        if raw_part and raw_part != strm_stem:
            queries.append(raw_part)
            cleaned_raw = re.sub(r"\[(?:1080p|720p|2160p|bdrip|hevc[^]]*|av1[^]]*|flac[^]]*|opus[^]]*|aac[^]]*|ma10p[^]]*)\]", " ", raw_part, flags=re.IGNORECASE)
            cleaned_raw = re.sub(r"\s+", " ", cleaned_raw).strip(" -")
            if cleaned_raw and cleaned_raw != raw_part:
                queries.append(cleaned_raw)
            # 从原文件名提取英文/罗马字主干作为兜底别名（例如 Oshi no Ko）
            stem_guess = re.sub(r"\[[^\]]*\]", " ", raw_part)
            stem_guess = re.sub(r"\b(?:19|20)\d{2}\b|\bS\d{1,2}E\d{1,4}\b|\bS\d{1,2}\b|\b(?:1080p|720p|bdrip|webrip|web-dl|av1|opus|hevc|flac|aac)\b", " ", stem_guess, flags=re.IGNORECASE)
            stem_guess = re.sub(r"[\s\-_]+", " ", stem_guess).strip()
            if len(stem_guess) >= 3 and stem_guess not in extra_aliases:
                extra_aliases.append(stem_guess)
        merged_aliases = tuple(dict.fromkeys(a for a in extra_aliases if a))

        for ep in ep_hints[:2]:
            if season >= 2 and ep <= 14:
                queries.append(f"{show_name} S{season:02d}E{ep:02d}")
                queries.append(f"{show_name} 第{season}季 {ep:02d}")
            else:
                queries.append(f"{show_name} {ep:02d}")
            for al in merged_aliases[:3]:
                if al and al != show_name:
                    if season >= 2 and ep <= 14:
                        queries.append(f"{al} S{season:02d}E{ep:02d}")
                        queries.append(f"{al} S{season} {ep:02d}")
                    else:
                        queries.append(f"{al} {ep:02d}")
                        queries.append(f"{al} S01E{ep:02d}")

        seen_urls: set[str] = set()
        candidates: list[tuple[int, dict[str, Any]]] = []
        for q in dict.fromkeys(queries):
            for item in self.search_xunlei(q):
                url = str(item.get("url") or "").strip()
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                sc, _ = score_subtitle_candidate(
                    item,
                    show_name=show_name,
                    episodes=ep_hints,
                    season=season,
                    aliases=merged_aliases,
                    duration_ms=duration_ms,
                )
                if sc >= 0:
                    candidates.append((sc, item))
            # 如果第一轮已经拿到高分 ASS 字幕，提前结束，避免多余请求
            if any(sc >= 80 for sc, _ in candidates):
                break

        if not candidates:
            return None, "未命中匹配的中文外挂字幕"
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1], "ok"

    def backfill_path(
        self,
        strm_path: Path,
        aliases: tuple[str, ...] = (),
        duration_ms: int = 0,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        if not needs_external_subtitle(strm_path, force=force):
            return {"action": "skip", "reason": "已有字幕或内封中字", "strm": str(strm_path)}

        show_name, season, episode = _parse_show_season_episode(strm_path)
        if not show_name or episode <= 0:
            return {"action": "skip", "reason": "无法识别剧名或集号", "strm": str(strm_path)}

        best, reason = self.pick_best_subtitle(
            show_name=show_name,
            season=season,
            episode=episode,
            strm_stem=strm_path.stem,
            aliases=aliases,
            duration_ms=duration_ms,
        )
        if best is None:
            return {"action": "miss", "reason": reason, "strm": str(strm_path)}

        ext = str(best.get("ext") or Path(str(best.get("name") or "")).suffix or "ass").strip().lstrip(".").lower()
        if ext not in {"ass", "srt", "ssa"}:
            ext = "ass"
        # 使用 .chi.default.<ext> 让 Emby 自动标记 IsDefault=true 并优先开启中文字幕
        target_path = strm_path.with_name(f"{strm_path.stem}.chi.default.{ext}")
        if dry_run:
            return {
                "action": "would_write",
                "sub_path": str(target_path),
                "source_name": best.get("name"),
                "strm": str(strm_path),
            }

        try:
            resp = self.http.get(str(best["url"]))
            resp.raise_for_status()
            data = _decode_subtitle_bytes(resp.content)
            tmp = target_path.with_suffix(target_path.suffix + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(target_path)
            return {
                "action": "written",
                "sub_path": str(target_path),
                "source_name": best.get("name"),
                "bytes": len(data),
                "strm": str(strm_path),
            }
        except Exception as exc:
            return {
                "action": "error",
                "reason": str(exc),
                "source_name": best.get("name"),
                "strm": str(strm_path),
            }

    def backfill_root(
        self,
        strm_root: str | Path,
        root_subpath: str = "",
        alias_lookup=None,
        dry_run: bool = False,
        force: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        """扫描 strm_root（或指定番剧子目录），为缺少中文字幕的生肉/BDRip 补全外挂字幕。"""
        base = Path(strm_root)
        target_dir = base / root_subpath.strip("/") if root_subpath.strip("/") else base
        if not target_dir.exists():
            return {"ok": False, "error": f"目录不存在：{target_dir}"}

        strms = sorted(target_dir.rglob("*.strm"))
        candidates = [p for p in strms if needs_external_subtitle(p, force=force)]
        if limit > 0:
            candidates = candidates[:limit]

        written = 0
        missed = 0
        errors = 0
        details: list[dict[str, Any]] = []
        alias_cache: dict[str, tuple[str, ...]] = {}

        for strm in candidates:
            show_name, _, _ = _parse_show_season_episode(strm)
            if show_name not in alias_cache:
                if callable(alias_lookup):
                    try:
                        alias_cache[show_name] = tuple(alias_lookup(show_name) or ())
                    except Exception:
                        alias_cache[show_name] = ()
                else:
                    alias_cache[show_name] = ()
            res = self.backfill_path(
                strm,
                aliases=alias_cache[show_name],
                dry_run=dry_run,
                force=force,
            )
            act = res.get("action")
            if act in {"written", "would_write"}:
                written += 1
            elif act == "miss":
                missed += 1
            elif act == "error":
                errors += 1
            if len(details) < 100:
                details.append(res)

        return {
            "ok": True,
            "dry_run": dry_run,
            "scanned_strms": len(strms),
            "candidates": len(candidates),
            "written": written,
            "missed": missed,
            "errors": errors,
            "details": details,
        }
