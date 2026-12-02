"""独立 TMDB 客户端（走配置代理，不依赖 MoviePilot settings）。"""

from __future__ import annotations

import logging
import sys
from datetime import date, datetime, timedelta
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

    def airing_episodes_today(self, tmdb_id: int, moment: datetime | None = None) -> list[tuple[int, int]]:
        """返回该番在今天或昨天（上海时区）播出的 (season, episode) 列表，供放送时间表抢更使用。"""
        if not self.api_key or not tmdb_id:
            return []
        today = shanghai_today(moment)
        today_str = today.isoformat()
        cache = (self.store.get_kv("tmdb_airing") if self.store else None) or {}
        if not isinstance(cache, dict) or cache.get("day") != today_str:
            cache = {"day": today_str, "shows": {}}
        shows_map = cache.setdefault("shows", {})
        key = str(int(tmdb_id))
        if key not in shows_map:
            payload = self._get(f"/3/tv/{int(tmdb_id)}")
            if payload is None:
                return []
            if tmdb_id not in self._genre_cache:
                self._genre_cache[tmdb_id] = genre_ids_in(payload)
            eps: list[list] = []
            for field_name in ("last_episode_to_air", "next_episode_to_air"):
                ep_obj = payload.get(field_name)
                if isinstance(ep_obj, dict):
                    air_str = str(ep_obj.get("air_date") or "").strip()
                    sn = int(ep_obj.get("season_number") or 0)
                    en = int(ep_obj.get("episode_number") or 0)
                    if air_str and sn > 0 and en > 0:
                        entry = [sn, en, air_str]
                        if entry not in eps:
                            eps.append(entry)
            shows_map[key] = eps
            if self.store:
                self.store.set_kv("tmdb_airing", cache)

        due: list[tuple[int, int]] = []
        yesterday = today - timedelta(days=1)
        for item in shows_map.get(key) or []:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            try:
                air_d = date.fromisoformat(str(item[2]))
            except ValueError:
                continue
            if yesterday <= air_d <= today:
                pair = (int(item[0]), int(item[1]))
                if pair not in due:
                    due.append(pair)
        return due

    def airing_meta(self, tmdb_id: int, moment: datetime | None = None) -> dict:
        """读取或拉取番剧最近/下集播出日期与星期（0=周一..6=周日），供周历驾驶舱展示。"""
        if not self.api_key or not tmdb_id:
            return {}
        today = shanghai_today(moment)
        today_str = today.isoformat()
        cache = (self.store.get_kv("tmdb_airing") if self.store else None) or {}
        if not isinstance(cache, dict) or cache.get("day") != today_str:
            self.airing_episodes_today(tmdb_id, moment)
            cache = (self.store.get_kv("tmdb_airing") if self.store else None) or {}
        shows_map = cache.get("shows") if isinstance(cache, dict) else {}
        key = str(int(tmdb_id))
        if not isinstance(shows_map, dict) or key not in shows_map:
            self.airing_episodes_today(tmdb_id, moment)
            cache = (self.store.get_kv("tmdb_airing") if self.store else None) or {}
            shows_map = (cache.get("shows") if isinstance(cache, dict) else {}) or {}

        rows = shows_map.get(key) or []
        parsed_rows: list[tuple[date, int, int]] = []
        for item in rows:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            try:
                d = date.fromisoformat(str(item[2]))
                parsed_rows.append((d, int(item[0]), int(item[1])))
            except ValueError:
                continue
        if not parsed_rows:
            return {}
        parsed_rows.sort(key=lambda x: x[0])
        chosen = parsed_rows[-1]
        return {
            "air_date": chosen[0].isoformat(),
            "weekday": chosen[0].weekday(),
            "season": chosen[1],
            "episode": chosen[2],
            "is_recent_or_upcoming": (today - chosen[0]).days <= 21,
        }

    def season_aired_bounds(
        self,
        tmdb_id: int,
        season: int,
        moment: datetime | None = None,
    ) -> tuple[int, int] | None:
        """返回指定季的 (总集数, 截至今日已播集数)，按日缓存于 SQLite kv['tmdb_season_bounds']。"""
        if not self.api_key or not tmdb_id or int(season or 0) <= 0:
            return None
        today = shanghai_today(moment)
        today_str = today.isoformat()
        cache = (self.store.get_kv("tmdb_season_bounds") if self.store else None) or {}
        if not isinstance(cache, dict) or cache.get("day") != today_str:
            cache = {"day": today_str, "seasons": {}}
        seasons_map = cache.setdefault("seasons", {})
        key = f"{int(tmdb_id)}|{int(season)}"
        if key not in seasons_map:
            payload = self._get(f"/3/tv/{int(tmdb_id)}/season/{int(season)}")
            prog = progress_from_season(payload, today)
            if prog is None:
                seasons_map[key] = None
            else:
                aired = int(prog.last_aired) if prog.last_aired is not None else int(prog.episode_count)
                seasons_map[key] = [int(prog.episode_count), aired]
            if self.store:
                self.store.set_kv("tmdb_season_bounds", cache)
        val = seasons_map.get(key)
        if isinstance(val, (list, tuple)) and len(val) >= 2:
            return int(val[0]), int(val[1])
        return None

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
