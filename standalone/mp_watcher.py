"""MoviePilot 订阅极速监控器：高频增量轮询 + 新订阅即时触发 + 防重复下载保护。"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any, Callable

import httpx

# 挂载 plugins.v2 为 anime115 包，100% 复用已验证的解析与过滤规则
_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

from anime115.anime_names import Show, parse_watchlist  # noqa: E402
from anime115.anime_subscribe import parse_cap_overrides, shows_from_subscriptions  # noqa: E402

log = logging.getLogger("anime115.mp")


def sub_key(row: dict) -> str:
    """唯一标识一条 MP 订阅（区分同番不同季）。"""
    sub_id = row.get("id")
    tmdbid = row.get("tmdbid") or row.get("tmdb_id") or 0
    season = row.get("season") or 0
    name = str(row.get("name") or row.get("keyword") or "").strip()
    if sub_id is not None:
        return f"id:{sub_id}|tmdb:{tmdbid}|s:{season}"
    return f"name:{name}|tmdb:{tmdbid}|s:{season}"


class MoviePilotClient:
    """轻量长连接客户端，内网轮询 /api/v1/subscribe/ 耗时 < 10ms。"""

    def __init__(self, base_url: str, api_key: str, timeout: float = 10.0):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = (api_key or "").strip()
        self._http = httpx.Client(
            timeout=timeout,
            headers={"X-API-KEY": self.api_key, "Accept": "application/json"},
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def list_subscriptions(self) -> list[dict]:
        if not self.configured:
            return []
        resp = self._http.get(f"{self.base_url}/api/v1/subscribe/")
        resp.raise_for_status()
        data = resp.json()
        return [row for row in (data or []) if isinstance(row, dict)]

    def clear_subscription_sites_if_needed(self, row: dict) -> bool:
        """新建动漫订阅若残留站点（非空数组），自动置空避免 MP 内置下载器与本服务重复下载。"""
        if not self.configured:
            return False
        sub_id = row.get("id")
        sites = row.get("sites")
        # MoviePilot 中 sites=[] 或 None 表示不启用内置站点搜索；[-1] 或正整数站点 ID 表示启用站点
        if sub_id is None or not sites:
            return False
        payload = dict(row)
        payload["sites"] = []
        try:
            resp = self._http.put(f"{self.base_url}/api/v1/subscribe/", json=payload)
            if resp.status_code == 200:
                log.info("已自动清空新动漫订阅 [%s S%s] 的内置站点 %s，交由独立 Anime115 接管",
                         row.get("name"), row.get("season") or 1, sites)
                return True
        except Exception as exc:
            log.warning("清空订阅 [%s] 站点失败：%s", row.get("name"), exc)
        return False


class SubscriptionWatcher:
    """增量监控 MoviePilot 订阅变化，发现新增动漫订阅立即触发单番急速搜片。"""

    def __init__(
        self,
        mp_client: MoviePilotClient,
        genres_of: Callable[[int], list[int] | None],
        aliases_of: Callable[[Show], list[str]],
        clear_sites: bool = True,
    ):
        self.mp = mp_client
        self.genres_of = genres_of
        self.aliases_of = aliases_of
        self.clear_sites = clear_sites

    def load_all(self, watchlist: str = "", cap_overrides: str = "") -> tuple[list[Show], list[dict], dict, list[dict]]:
        """返回 (shows, skipped_notes, season_caps, raw_mp_rows)。"""
        rows = self.mp.list_subscriptions() if self.mp.configured else []
        mp_shows, skipped = shows_from_subscriptions(
            rows,
            genres_of=self.genres_of,
            aliases_of=self.aliases_of,
        )
        manual = parse_watchlist(watchlist) if watchlist.strip() else []
        merged = _merge_shows(mp_shows, manual)
        caps = _extract_caps(rows, cap_overrides)
        return merged, skipped, caps, rows

    def detect_new_anime(
        self,
        known_keys: set[str] | None,
        watchlist: str = "",
        cap_overrides: str = "",
    ) -> tuple[list[Show], set[str], dict]:
        """对比上次快照，找出刚在 MP 中新增的动漫订阅。首次启动（known_keys is None）只建立基线不重复扫全量。"""
        rows = self.mp.list_subscriptions() if self.mp.configured else []
        current_keys = {sub_key(r) for r in rows}
        caps = _extract_caps(rows, cap_overrides)
        if known_keys is None:
            return [], current_keys, caps

        added_rows = [r for r in rows if sub_key(r) not in known_keys]
        if not added_rows:
            return [], current_keys, caps

        new_shows, _ = shows_from_subscriptions(
            added_rows,
            genres_of=self.genres_of,
            aliases_of=self.aliases_of,
        )
        if new_shows and self.clear_sites:
            anime_keys = {(s.tmdb_id or 0, s.season or 0, s.keyword) for s in new_shows}
            for r in added_rows:
                r_tmdb = int(r.get("tmdbid") or 0)
                r_season = int(r.get("season") or 0)
                r_name = str(r.get("keyword") or r.get("name") or "").strip()
                if (r_tmdb, r_season, r_name) in anime_keys or any(s.tmdb_id and s.tmdb_id == r_tmdb for s in new_shows):
                    self.mp.clear_subscription_sites_if_needed(r)
        return new_shows, current_keys, caps


def _merge_shows(primary: list[Show], extra: list[Show]) -> list[Show]:
    out = []
    seen = set()
    for show in [*primary, *extra]:
        key = (show.tmdb_id or 0, show.season or 0, show.keyword)
        if key in seen:
            continue
        seen.add(key)
        out.append(show)
    return out


def _extract_caps(rows: list[dict], overrides_text: str) -> dict:
    caps: dict[tuple[str, int], int] = {}
    for row in rows or []:
        name = str(row.get("name") or "").strip()
        keyword = str(row.get("keyword") or "").strip()
        try:
            season = int(row.get("season") or 0)
            total = int(row.get("total_episode") or 0)
        except (TypeError, ValueError):
            continue
        if season > 0 and total > 0:
            if name:
                caps[(name, season)] = total
            if keyword and keyword != name:
                caps[(keyword, season)] = total
    caps.update(parse_cap_overrides(overrides_text))
    return caps
