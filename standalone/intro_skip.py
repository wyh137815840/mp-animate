"""自动片头片尾跳过（Intro/ED Skip）引擎：零视频下载，经 ARM/AniList/Bangumi + AniSkip 获取社区 OP/ED 时间轴并写入 Emby Chapter API。"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .emby import EmbyClient
from .store import StateStore
from .subtitles import _parse_show_season_episode

log = logging.getLogger("anime115.intro_skip")

_ROMAN_SEASON = {2: "ii", 3: "iii", 4: "iv", 5: "v", 6: "vi"}
_ORDINAL_SEASON = {2: "2nd", 3: "3rd", 4: "4th", 5: "5th", 6: "6th"}
_ASCII_TITLE_RE = re.compile(r"\]\s*([A-Za-z][A-Za-z0-9\s:'\-!?,._]{3,60}?)\s*(?:\[\d|\s-\s\d|\bS\d{1,2}E\d)", re.IGNORECASE)


def parse_aniskip_response(
    payload: dict[str, Any] | None,
    runtime_sec: float = 0.0,
) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    """解析 AniSkip v2 skip-times 响应，校验时长合理性并返回 (op_range, ed_range)。"""
    if not isinstance(payload, dict) or not payload.get("found"):
        return None, None
    results = payload.get("results") or []
    if not isinstance(results, list):
        return None, None

    op_range: tuple[float, float] | None = None
    ed_range: tuple[float, float] | None = None
    max_sec = (float(runtime_sec) + 12.0) if runtime_sec and runtime_sec > 120.0 else 0.0

    for row in results:
        if not isinstance(row, dict):
            continue
        stype = str(row.get("skipType") or "").strip().lower()
        interval = row.get("interval") or {}
        if not isinstance(interval, dict):
            continue
        try:
            start = float(interval.get("startTime"))
            end = float(interval.get("endTime"))
        except (TypeError, ValueError):
            continue
        dur = end - start
        if start < 0.0 or dur < 15.0 or dur > 165.0:
            continue
        if max_sec > 0.0 and (start >= max_sec or end > max_sec):
            continue
        if stype in {"op", "mixed-op"} and op_range is None:
            op_range = (round(start, 3), round(end, 3))
        elif stype in {"ed", "mixed-ed"} and ed_range is None:
            ed_range = (round(start, 3), round(end, 3))

    return op_range, ed_range


def _title_has_season_hint(title_blob: str, season: int) -> bool:
    if season <= 1:
        # 第 1 季排除带明确续季词的条目
        return not bool(
            re.search(
                r"(?:\b(?:2nd|3rd|4th|5th)\s+season\b|\bseason\s*[2-9]\b|第[2-9二三四五]期|\b(?:ii|iii|iv)\b)",
                title_blob,
                re.IGNORECASE,
            )
        )
    roman = _ROMAN_SEASON.get(season, "")
    ordinal = _ORDINAL_SEASON.get(season, f"{season}th")
    patterns = [
        rf"\bseason\s*0?{season}\b",
        rf"\b{ordinal}\s+season\b",
        rf"\bs0?{season}\b",
        rf"第\s*0?{season}\s*[季期]",
        rf"{season}\s*期",
    ]
    if roman:
        patterns.append(rf"(?<![a-z]){roman}(?![a-z])")
    return any(re.search(p, title_blob, re.IGNORECASE) for p in patterns)


def _extract_stem_romaji(stem: str) -> str:
    # 去掉前缀 "剧名 - S01E01 - "
    cleaned = re.sub(r"^.+?\s-\sS\d{1,2}E\d{1,4}\s-\s", "", stem or "", flags=re.IGNORECASE)
    m = _ASCII_TITLE_RE.search(cleaned)
    if m:
        cand = m.group(1).replace("_", " ").strip(" -._")
        cand = re.sub(r"\bS\d+\b|\bSeason\s*\d+\b", "", cand, flags=re.IGNORECASE).strip()
        if len(cand) >= 4:
            return cand
    return ""


class IntroSkipper:
    """番剧片头/片尾时间点自动检索并同步至 Emby Chapter API。"""

    ARM_URL = "https://arm.haglund.dev/api/v2/themoviedb"
    ANILIST_URL = "https://graphql.anilist.co"
    BGM_SEARCH_URL = "https://api.bgm.tv/v0/search/subjects"
    ANISKIP_URL = "https://api.aniskip.com/v2/skip-times"

    def __init__(self, emby: EmbyClient, store: StateStore | None = None, proxy: str = "", timeout: float = 12.0):
        self.emby = emby
        self.store = store
        norm_proxy = (proxy or "").strip()
        if norm_proxy and "://" not in norm_proxy:
            norm_proxy = "http://" + norm_proxy
        self._http = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            proxy=norm_proxy or None,
            headers={"User-Agent": "Anime115-Standalone/2.1"},
        )
        self._aniskip_cache: dict[tuple[int, int], tuple[tuple[float, float] | None, tuple[float, float] | None]] = {}

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _load_mal_cache(self) -> dict[str, dict[str, Any]]:
        if self.store is None:
            return {}
        raw = self.store.get_kv("mal_id_cache")
        return raw if isinstance(raw, dict) else {}

    def _save_mal_cache(self, cache: dict[str, dict[str, Any]]) -> None:
        if self.store is not None:
            self.store.set_kv("mal_id_cache", cache)

    def _arm_mal_ids(self, tmdb_id: int) -> list[int]:
        if not tmdb_id or tmdb_id <= 0:
            return []
        try:
            r = self._http.get(self.ARM_URL, params={"id": int(tmdb_id)})
            if r.status_code != 200:
                return []
            rows = r.json()
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                return []
            out: list[int] = []
            for item in rows:
                if isinstance(item, dict) and item.get("myanimelist"):
                    mid = int(item["myanimelist"])
                    if mid > 0 and mid not in out:
                        out.append(mid)
            return out
        except Exception as exc:
            log.debug("ARM 查询 tmdb=%s 失败：%s", tmdb_id, exc)
            return []

    def _bgm_japanese_title(self, keyword: str) -> str:
        if not keyword:
            return ""
        try:
            r = self._http.post(
                self.BGM_SEARCH_URL,
                json={"keyword": keyword, "filter": {"type": [2]}},
            )
            if r.status_code == 200:
                items = (r.json() or {}).get("data") or []
                for it in items[:3]:
                    if isinstance(it, dict) and it.get("name"):
                        return str(it["name"]).strip()
        except Exception:
            pass
        return ""

    def _search_anilist_mal(self, queries: list[str], season: int, allowed_mal_ids: set[int] | None = None) -> int:
        gql = (
            "query ($s: String) { Page(perPage: 8) { "
            "media(search: $s, type: ANIME, format_in: [TV, TV_SHORT, ONA]) { "
            "idMal seasonYear episodes title { romaji english native } } } }"
        )
        seen_q: set[str] = set()
        for q in queries:
            q_clean = (q or "").strip()
            if not q_clean or q_clean.lower() in seen_q:
                continue
            seen_q.add(q_clean.lower())
            try:
                r = self._http.post(self.ANILIST_URL, json={"query": gql, "variables": {"s": q_clean}})
                if r.status_code != 200:
                    continue
                media_list = (((r.json() or {}).get("data") or {}).get("Page") or {}).get("media") or []
            except Exception:
                continue

            best_id = 0
            best_score = -1
            for m in media_list:
                if not isinstance(m, dict) or not m.get("idMal"):
                    continue
                mid = int(m["idMal"])
                t = m.get("title") or {}
                blob = f"{t.get('romaji') or ''} | {t.get('english') or ''} | {t.get('native') or ''}"
                score = 10
                if allowed_mal_ids and mid in allowed_mal_ids:
                    score += 50
                if _title_has_season_hint(blob, season):
                    score += 30
                elif season >= 2:
                    score -= 25
                if score > best_score and score >= 25:
                    best_score = score
                    best_id = mid
            if best_id > 0:
                return best_id
        return 0

    def resolve_mal_id(
        self,
        show_name: str,
        season: int = 1,
        *,
        tmdb_id: int = 0,
        aliases: list[str] | tuple[str, ...] = (),
        strm_stem: str = "",
    ) -> int:
        """多源映射解析某部番指定季的 MyAnimeList ID（带持久化缓存）。"""
        s_no = max(1, int(season or 1))
        cache_key = f"{show_name}|t{int(tmdb_id or 0)}|s{s_no}"
        cache = self._load_mal_cache()
        now = time.time()
        hit = cache.get(cache_key)
        if isinstance(hit, dict):
            mid = int(hit.get("mal_id") or 0)
            age = now - float(hit.get("at") or 0)
            if (mid > 0 and age < 30 * 86400) or (mid == 0 and age < 3 * 86400):
                return mid

        arm_ids = self._arm_mal_ids(tmdb_id) if tmdb_id else []
        if s_no == 1 and len(arm_ids) == 1:
            mal_id = arm_ids[0]
            cache[cache_key] = {"mal_id": mal_id, "at": now}
            self._save_mal_cache(cache)
            return mal_id

        queries: list[str] = []
        stem_romaji = _extract_stem_romaji(strm_stem)
        if stem_romaji:
            queries.append(f"{stem_romaji} Season {s_no}" if s_no >= 2 else stem_romaji)
        for alias in aliases or ():
            a = str(alias or "").strip()
            if not a:
                continue
            # AniList 对日文原名与英文/罗马音检索最准
            if re.search(r"[ぁ-んァ-ン]|[A-Za-z]{3,}", a):
                queries.append(f"{a} {s_no}" if s_no >= 2 else a)
        jp_name = self._bgm_japanese_title(f"{show_name} 第{s_no}季" if s_no >= 2 else show_name)
        if jp_name:
            queries.insert(0, jp_name)
        if not queries and show_name:
            queries.append(show_name)

        mal_id = self._search_anilist_mal(queries, s_no, allowed_mal_ids=set(arm_ids) if arm_ids else None)
        if mal_id <= 0 and arm_ids:
            # ARM 按季度顺序排列，若 AniList 未细分，S1 取首项，多季有对应项时回退对应索引
            if s_no == 1:
                mal_id = arm_ids[0]
            elif len(arm_ids) >= s_no:
                mal_id = arm_ids[s_no - 1]

        cache[cache_key] = {"mal_id": int(mal_id or 0), "at": now}
        self._save_mal_cache(cache)
        return int(mal_id or 0)

    def fetch_skip_times(
        self,
        mal_id: int,
        episode: int,
        runtime_sec: float = 0.0,
    ) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
        """从 AniSkip 获取单集 OP/ED 区间。"""
        if mal_id <= 0 or episode <= 0:
            return None, None
        ck = (int(mal_id), int(episode))
        if ck in self._aniskip_cache:
            return self._aniskip_cache[ck]
        try:
            r = self._http.get(
                f"{self.ANISKIP_URL}/{int(mal_id)}/{int(episode)}",
                params=[("types", "op"), ("types", "ed"), ("types", "mixed-op"), ("types", "mixed-ed"), ("episodeLength", "0")],
            )
            if r.status_code != 200:
                self._aniskip_cache[ck] = (None, None)
                return None, None
            parsed = parse_aniskip_response(r.json(), runtime_sec=runtime_sec)
            self._aniskip_cache[ck] = parsed
            return parsed
        except Exception as exc:
            log.debug("AniSkip 查询 mal=%s ep=%s 失败：%s", mal_id, episode, exc)
            return None, None

    def sync_episodes(
        self,
        library_name: str,
        *,
        target_paths: set[str] | None = None,
        root_filter: str = "",
        show_meta_of: Callable[[str, int], tuple[int, list[str]]] | None = None,
        dry_run: bool = False,
        force: bool = False,
        limit: int = 150,
    ) -> dict[str, Any]:
        """批量或按路径为 Emby 动漫剧集补齐 OP/ED 跳过章节标记。"""
        if not self.emby.configured:
            return {"ok": False, "error": "未配置 Emby 连接", "written": 0, "scanned": 0}
        if not dry_run and not self.emby.has_chapter_api():
            return {"ok": False, "error": "Emby 未安装 Chapter API 插件", "written": 0, "scanned": 0}

        episodes = self.emby.list_library_episodes(library_name)
        done_map: dict[str, str] = {}
        if self.store is not None and not force:
            saved = self.store.get_kv("intro_skip_done")
            if isinstance(saved, dict):
                done_map = saved

        wanted_paths = {str(p) for p in (target_paths or set()) if p}
        sub_filter = (root_filter or "").strip().lower()

        scanned = 0
        written = 0
        skipped = 0
        details: list[dict[str, Any]] = []

        for ep_item in episodes:
            if scanned >= max(1, int(limit)):
                break
            path_str = str(ep_item.get("Path") or "")
            item_id = str(ep_item.get("Id") or "")
            if not path_str or not item_id:
                continue
            if wanted_paths and path_str not in wanted_paths:
                continue
            if sub_filter and sub_filter not in path_str.lower() and sub_filter not in str(ep_item.get("SeriesName") or "").lower():
                continue

            existing_chaps = ep_item.get("Chapters") or []
            has_intro = any(
                isinstance(c, dict) and c.get("MarkerType") in {"IntroStart", "IntroEnd", "CreditsStart"}
                for c in existing_chaps
            )
            if has_intro and not force:
                skipped += 1
                continue
            if not force and item_id in done_map:
                skipped += 1
                continue

            p = Path(path_str)
            show_name, s_no, ep_no = _parse_show_season_episode(p)
            if not show_name:
                show_name = str(ep_item.get("SeriesName") or "").strip()
            s_no = s_no or int(ep_item.get("ParentIndexNumber") or 1)
            ep_no = ep_no or int(ep_item.get("IndexNumber") or 0)
            if s_no <= 0 or ep_no <= 0:
                skipped += 1
                continue

            scanned += 1
            tmdb_id = 0
            aliases: list[str] = []
            if callable(show_meta_of):
                try:
                    tmdb_id, aliases = show_meta_of(show_name, s_no)
                except Exception:
                    tmdb_id, aliases = 0, []

            mal_id = self.resolve_mal_id(
                show_name,
                s_no,
                tmdb_id=tmdb_id,
                aliases=aliases,
                strm_stem=p.stem,
            )
            if mal_id <= 0:
                skipped += 1
                continue

            run_ticks = int(ep_item.get("RunTimeTicks") or 0)
            runtime_s = (run_ticks / 10_000_000.0) if run_ticks > 0 else 0.0
            op_range, ed_range = self.fetch_skip_times(mal_id, ep_no, runtime_sec=runtime_s)
            if not op_range and not ed_range:
                skipped += 1
                continue

            if dry_run:
                written += 1
                details.append({"item_id": item_id, "show": show_name, "season": s_no, "episode": ep_no, "op": op_range, "ed": ed_range, "dry_run": True})
                continue

            res = self.emby.set_intro_markers(item_id, op_range, ed_range, force=force)
            if res.get("action") == "written":
                written += 1
                done_map[item_id] = f"{mal_id}:{ep_no}"
                details.append({"item_id": item_id, "show": show_name, "season": s_no, "episode": ep_no, "op": op_range, "ed": ed_range})
            else:
                skipped += 1

        if not dry_run and written > 0 and self.store is not None:
            self.store.set_kv("intro_skip_done", done_map)

        return {
            "ok": True,
            "dry_run": dry_run,
            "scanned": scanned,
            "written": written,
            "skipped": skipped,
            "items": details[:50],
        }
