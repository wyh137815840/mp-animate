"""独立 TMDB 客户端（走配置代理，不依赖 MoviePilot settings）。"""

from __future__ import annotations

import logging
import sys
from datetime import date, datetime
from pathlib import Path

import httpx

_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

from anime115.anime_names import Show  # noqa: E402
from anime115.anime_tmdb import (  # noqa: E402
    SeasonProgress,
    genre_ids_in,
    progress_from_season,
    resolve_tv_id,
    shanghai_today,
)

log = logging.getLogger("anime115.tmdb")


class StandaloneTmdb:
    """带内存与 SQLite 双层缓存的 TMDB 查询客户端。"""

    def __init__(self, api_key: str, domain: str = "api.themoviedb.org", proxy: str = "", store=None):
        self.api_key = (api_key or "").strip()
        clean_domain = (domain or "api.themoviedb.org").strip()
        for p in ("https://", "http://"):
            if clean_domain.startswith(p):
                clean_domain = clean_domain[len(p):]
        self.domain = clean_domain.strip("/") or "api.themoviedb.org"
        norm_proxy = (proxy or "").strip()
        if norm_proxy and "://" not in norm_proxy:
            norm_proxy = "http://" + norm_proxy
        self.store = store
        self._http = httpx.Client(
            timeout=15.0,
            follow_redirects=True,
            proxy=norm_proxy or None,
            headers={"User-Agent": "Anime115-Standalone/2.0", "Accept": "application/json"},
        )
        self._genre_cache: dict[int, list[int] | None] = {}

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _get(self, path: str, query: dict | None = None) -> dict | None:
        if not self.api_key:
            return None
        params = {"api_key": self.api_key, "language": "zh-CN", **(query or {})}
        url = f"https://{self.domain}{path}"
        try:
            resp = self._http.get(url, params=params)
            if resp.status_code != 200:
                return None
            data = resp.json()
            return data if isinstance(data, dict) else None
        except Exception as exc:
            log.debug("TMDB 请求失败 %s: %s", path, type(exc).__name__)
            return None

    def genre_ids(self, tmdb_id: int) -> list[int] | None:
        if not self.api_key or not tmdb_id:
            return None
        if tmdb_id not in self._genre_cache:
            payload = self._get(f"/3/tv/{int(tmdb_id)}")
            self._genre_cache[tmdb_id] = genre_ids_in(payload) if payload is not None else None
        return self._genre_cache[tmdb_id]

    def aliases_of(self, show: Show) -> list[str]:
        if not self.api_key or show is None or not getattr(show, "tmdb_id", None):
            return []
        today = datetime.now().strftime("%Y-%m-%d")
        cache = (self.store.get_kv("tmdb_aliases") if self.store else None) or {}
        if not isinstance(cache, dict) or cache.get("day") != today:
            cache = {"day": today, "titles": {}}
        titles = cache.setdefault("titles", {})
        key = str(show.tmdb_id)
        if key not in titles:
            found: set[str] = set()
            for sub_path in (f"/3/tv/{int(show.tmdb_id)}/alternative_titles", f"/3/tv/{int(show.tmdb_id)}/translations"):
                payload = self._get(sub_path)
                if not payload:
                    continue
                for item in payload.get("results") or []:
                    if isinstance(item, dict) and item.get("title"):
                        found.add(str(item["title"]))
                trans = payload.get("translations")
                if isinstance(trans, dict):
                    trans = list(trans.values())
                for item in trans or []:
                    if isinstance(item, dict):
                        d = item.get("data") or {}
                        for k in ("title", "name"):
                            if d.get(k):
                                found.add(str(d[k]))
            if found:
                titles[key] = sorted(found)
                if self.store:
                    self.store.set_kv("tmdb_aliases", cache)
        return titles.get(key) or []

    def bounds_factory(self, moment: datetime | None = None):
        today: date = shanghai_today(moment)
        ids: dict[str, int] = {}
        season_cache: dict[tuple[int, int], SeasonProgress | None] = {}

        def bounds(show: Show, season: int) -> tuple[int, int | None] | None:
            if not self.api_key or (not show.airing and not show.tmdb_id):
                return None
            tv_id = show.tmdb_id
            if not tv_id:
                if show.keyword not in ids:
                    ids[show.keyword] = resolve_tv_id(
                        show,
                        lambda q: (self._get("/3/search/tv", {"query": q}) or {}).get("results") or [],
                    ) or 0
                tv_id = ids[show.keyword]
            if not tv_id:
                return None
            ck = (tv_id, season)
            if ck not in season_cache:
                season_cache[ck] = progress_from_season(self._get(f"/3/tv/{int(tv_id)}/season/{int(season)}"), today)
            prog = season_cache[ck]
            return (prog.episode_count, prog.last_aired) if prog is not None else None

        return bounds
