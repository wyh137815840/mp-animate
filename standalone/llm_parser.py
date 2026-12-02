"""低成本 LLM 疑难片名/集数/目录对齐兜底解析器（仅在正则卡壳时触发 + SQLite 永久缓存 + 高置信度安全护栏）。"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

import httpx

from .config import ServiceConfig
from .steward import normalize_cursor_model
from .store import StateStore

log = logging.getLogger("anime115.llm_parser")

_CACHE_KEY = "llm_parse_cache"
_MAX_CACHE_ITEMS = 2000


def _extract_json_obj(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    # 剥离 ```json ... ``` 代码块包裹
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if fence:
        raw = fence.group(1).strip()
    else:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start : end + 1]
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _cache_id(kind: str, *parts: str) -> str:
    joined = "|".join([kind, *(str(p or "") for p in parts)])
    return hashlib.sha1(joined.encode("utf-8", errors="ignore")).hexdigest()[:20]


class LlmFallbackParser:
    """规则主力、模型兜底的结构化解析器。

    安全护栏：
    1. 仅在正则无法识别（uncertain / 集数对不上 / 找不到已有目录 / 缺集猎手未命中）时触发；
    2. 强制 JSON 输出 + 高置信度门槛（episode >= 0.85, folder >= 0.88, rescue >= 0.88）；
    3. 必须通过物理边界二次校验（is_extra=False、集号 <= season_cap、目录名必须原样存在于已有目录列表）；
    4. SQLite 永久缓存，同一文件/目录绝不重复调用；网关超时/异常时静默降级返回 None。
    """

    def __init__(self, cfg: ServiceConfig, store: StateStore | None = None, timeout: float = 18.0):
        self.cfg = cfg
        self.store = store
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.cfg.llm_parse_enabled and self.cfg.llm_base_url and self.cfg.llm_api_key)

    @property
    def model(self) -> str:
        chosen = self.cfg.llm_parse_model or self.cfg.llm_model
        return normalize_cursor_model(chosen)

    def _cache_get(self, key: str) -> tuple[bool, Any]:
        if self.store is None:
            return False, None
        data = self.store.get_kv(_CACHE_KEY)
        if isinstance(data, dict) and key in data:
            return True, data[key]
        return False, None

    def _cache_set(self, key: str, value: Any) -> None:
        if self.store is None:
            return
        data = self.store.get_kv(_CACHE_KEY)
        if not isinstance(data, dict):
            data = {}
        data[key] = value
        if len(data) > _MAX_CACHE_ITEMS:
            # 保留最新写入的条目
            keys = list(data.keys())[-_MAX_CACHE_ITEMS:]
            data = {k: data[k] for k in keys}
        self.store.set_kv(_CACHE_KEY, data)

    def _call_json(self, system_prompt: str, user_prompt: str, max_tokens: int = 240) -> dict[str, Any] | None:
        if not self.configured:
            return None
        url = self.cfg.llm_base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.cfg.llm_api_key}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    url,
                    headers=headers,
                    json={
                        "model": self.model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                    },
                )
            if resp.status_code != 200:
                log.debug("LLM 兜底解析 HTTP %s", resp.status_code)
                return None
            msg = (((resp.json() or {}).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            return _extract_json_obj(str(msg))
        except Exception as exc:
            log.debug("LLM 兜底解析异常（静默降级）：%s", type(exc).__name__)
            return None

    def parse_episode_filename(
        self,
        show_name: str,
        filename: str,
        task_season: int = 1,
        season_cap: int | None = None,
    ) -> tuple[int, int] | None:
        """兜底识别疑难视频文件名的 (season, episode)；拿不准或属于花絮一律返回 None。"""
        if not self.configured or not filename:
            return None
        ck = _cache_id("ep", show_name, filename, str(task_season or 0), str(season_cap or 0))
        hit, cached = self._cache_get(ck)
        if hit:
            if isinstance(cached, list) and len(cached) == 2:
                return int(cached[0]), int(cached[1])
            return None

        sys_p = (
            "你是动漫媒体库文件名解析专家。根据番剧名与文件名，判断该文件是否为 TV 正片单集及它的季号(season)与集号(episode)。\n"
            "严格只返回 JSON 对象，不要输出其他任何文字：\n"
            '{"season": 1, "episode": 12, "is_extra": false, "confidence": 0.95, "reason": "简短说明"}\n'
            "规则：\n"
            "- PV/CM/NCOP/NCED/SP/OVA/OAD/Movie/剧场版/总集篇(.5)/特典/预告/花絮/OST 必须设 is_extra=true；\n"
            "- 剧名本身自带的数字（如 2.5-jigen、86、Mob Psycho 100）绝不是集号；\n"
            "- 无法确认时设 confidence <= 0.5。"
        )
        user_p = (
            f"番剧名: {show_name}\n"
            f"任务季号提示: {task_season or 1}\n"
            f"本季集数上限: {season_cap or '未知'}\n"
            f"文件名: {filename}"
        )
        obj = self._call_json(sys_p, user_p, max_tokens=180)
        result: tuple[int, int] | None = None
        if isinstance(obj, dict):
            try:
                conf = float(obj.get("confidence") or 0.0)
                is_extra = bool(obj.get("is_extra", True))
                sn = int(obj.get("season") or 0)
                ep = int(obj.get("episode") or 0)
                cap_ok = (not season_cap) or (ep <= int(season_cap))
                if not is_extra and conf >= 0.85 and sn >= 1 and ep >= 1 and cap_ok:
                    result = (sn, ep)
            except (TypeError, ValueError):
                result = None

        self._cache_set(ck, list(result) if result else None)
        if result:
            log.info("LLM 兜底识别成功 [%s] %s -> S%02dE%02d (%s)", show_name, filename[:60], result[0], result[1], self.model)
        return result

    def match_existing_folder(self, show_name: str, existing_folders: list[str]) -> str:
        """新建剧目录前，向 LLM 核对库根下是否已有同番异名/别名目录，杜绝目录分裂。"""
        if not self.configured or not show_name or not existing_folders:
            return ""
        clean_folders = [str(f).strip() for f in existing_folders if str(f).strip()]
        if not clean_folders:
            return ""
        # 仅当候选目录较多时按共同字符粗筛前 25 个以节省 token
        if len(clean_folders) > 35:
            kw_chars = {ch for ch in show_name.lower() if ch.isalnum()}
            scored = sorted(
                clean_folders,
                key=lambda f: len(kw_chars & {ch for ch in f.lower() if ch.isalnum()}),
                reverse=True,
            )
            candidates = scored[:25]
        else:
            candidates = clean_folders

        ck = _cache_id("folder", show_name, ",".join(sorted(candidates)))
        hit, cached = self._cache_get(ck)
        if hit:
            return str(cached) if cached and str(cached) in clean_folders else ""

        sys_p = (
            "你是动漫媒体库目录去重专家。判断目标番剧名是否与给定已有目录列表中的某一个是**同一部动画**（如简繁/翻译/副标题/括号年份差异）。\n"
            "不同动画（哪怕词很像，如『青梅竹马的恋爱喜剧无法成立』与『青梅竹马绝对不会输的恋爱喜剧』）必须返回空字符串。\n"
            '严格只返回 JSON：{"matched_folder": "完全原样的目录名或空字符串", "confidence": 0.95}'
        )
        user_p = f"目标番剧名: {show_name}\n已有目录列表:\n" + "\n".join(f"- {f}" for f in candidates)
        obj = self._call_json(sys_p, user_p, max_tokens=160)
        matched = ""
        if isinstance(obj, dict):
            cand = str(obj.get("matched_folder") or "").strip()
            try:
                conf = float(obj.get("confidence") or 0.0)
            except (TypeError, ValueError):
                conf = 0.0
            if cand and cand in clean_folders and conf >= 0.88:
                matched = cand

        self._cache_set(ck, matched or None)
        if matched:
            log.info("LLM 兜底复用已有目录 [%s] -> [%s] (%s)", show_name, matched, self.model)
        return matched

    def rescue_missing_candidates(
        self,
        show_name: str,
        season: int,
        missing_episodes: list[int],
        dropped_torrents: list[Any],
    ) -> list[tuple[Any, int, int]]:
        """缺集猎手兜底：当正则漏掉异名/缩写种子时，一次性批量请 LLM 判别最多 15 条候选。"""
        if not self.configured or not missing_episodes or not dropped_torrents:
            return []
        miss_set = {int(e) for e in missing_episodes if int(e) > 0}
        batch = list(dropped_torrents)[:15]
        if not batch:
            return []

        lines = [f"{idx}. {getattr(t, 'title', '')}" for idx, t in enumerate(batch)]
        ck = _cache_id("rescue", show_name, str(season), ",".join(map(str, sorted(miss_set))), "\n".join(lines))
        hit, cached = self._cache_get(ck)
        if hit:
            out = []
            if isinstance(cached, list):
                for row in cached:
                    if isinstance(row, list) and len(row) == 3 and 0 <= int(row[0]) < len(batch):
                        out.append((batch[int(row[0])], int(row[1]), int(row[2])))
            return out

        sys_p = (
            "你是动漫种子识别专家。从候选列表中找出**确属目标番剧、目标季、且为所需缺集正片**的条目（排除 PV/CM/OST/OVA/剧场版/非目标番/非目标季）。\n"
            '严格只返回 JSON：{"matches": [{"index": 0, "season": 1, "episode": 5, "confidence": 0.92}]}'
        )
        user_p = (
            f"目标番剧: {show_name} (第 {season} 季)\n"
            f"所需缺集: {sorted(miss_set)}\n"
            f"候选种子:\n" + "\n".join(lines)
        )
        obj = self._call_json(sys_p, user_p, max_tokens=320)
        saved_rows: list[list[int]] = []
        rescued: list[tuple[Any, int, int]] = []
        if isinstance(obj, dict) and isinstance(obj.get("matches"), list):
            for m in obj["matches"]:
                if not isinstance(m, dict):
                    continue
                try:
                    idx = int(m.get("index"))
                    sn = int(m.get("season") or season)
                    ep = int(m.get("episode") or 0)
                    conf = float(m.get("confidence") or 0.0)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(batch) and ep in miss_set and conf >= 0.88:
                    saved_rows.append([idx, sn, ep])
                    rescued.append((batch[idx], sn, ep))

        self._cache_set(ck, saved_rows)
        if rescued:
            log.info("LLM 缺集兜底捞回 [%s S%02d] %d 条候选 (%s)", show_name, season, len(rescued), self.model)
        return rescued
