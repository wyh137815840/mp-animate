"""独立轻量容器主调度与任务执行引擎（核心原则：快速响应）。"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from dataclasses import replace as dc_replace
from datetime import datetime
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

import anime115.anime_jobs as anime_jobs  # noqa: E402
from anime115.anime_dmhy import SearchOptions  # noqa: E402
from anime115.anime_jobs import (  # noqa: E402
    JobConfig,
    JobStopped,
    _resolve_episode,
    new_task,
    run_daily,
    run_flatten,
    run_organize,
    run_split,
    run_strm,
)
from anime115.anime_names import Show  # noqa: E402
from anime115.anime_pan import CookieSession  # noqa: E402
from anime115.anime_progress import advance, format_progress, format_state  # noqa: E402

from .config import ServiceConfig
from .emby import EmbyClient
from .healer import heal_dead_seeds
from .intro_skip import IntroSkipper
from .llm_parser import LlmFallbackParser
from .missing_hunter import run_missing_hunter
from .mp_watcher import MoviePilotClient, SubscriptionWatcher
from .play import Direct115Resolver, build_play_url, choose_strm_template
from .sources import MultiSourceAggregator
from .steward import CursorStewardAssistant, WatchSteward
from .store import StateStore
from .subtitles import SUBTITLE_EXTS, SubtitleBackfiller, _strip_year, needs_external_subtitle
from .tmdb import StandaloneTmdb

log = logging.getLogger("anime115.runner")

_SUB_DOWNLOAD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class AnimeService:
    """常驻轻量服务：
    - 每 15s 增量轮询 MoviePilot 订阅（同时支持 Webhook 0ms 唤醒），发现新增番剧立即定向搜片离线；
    - 新提交离线后自动开启 15 分钟高频整理窗口（每 60s 检查一次 115 完成状态，秒级落地 .strm 并刷 Emby）；
    - 多站点并发搜索（AnimeGarden + Mikan + Nyaa + AcgnX + DMHY）；
    - .strm 写入模板与 AV 仓库（Av115Scraper/redirect）保持 100% 一致，同时本容器自带 /redirect 直链签名能力。
    """

    def __init__(self, config: ServiceConfig):
        self.cfg = config
        self.store = StateStore(config.db_path)
        self.cancel = threading.Event()
        self.wake_watch = threading.Event()
        self.wake_organize = threading.Event()
        self._job_lock = threading.Lock()
        self._turbo_until = 0.0
        self._turbo_hashes: set[str] = set()
        self._progress: dict = self.store.get_kv("progress") or {}
        self._known_sub_keys: set[str] | None = None
        self._threads: list[threading.Thread] = []

        self.mp = MoviePilotClient(config.mp_url, config.mp_api_key)
        self.tmdb = StandaloneTmdb(config.tmdb_api_key, config.tmdb_domain, config.proxy_host, store=self.store)
        self.watcher = SubscriptionWatcher(
            self.mp,
            genres_of=self.tmdb.genre_ids,
            aliases_of=self.tmdb.aliases_of,
            clear_sites=config.clear_mp_sites,
        )
        self.sources = MultiSourceAggregator(config.sources, proxy=config.proxy_host)
        self.emby = EmbyClient(config.emby_host, config.emby_api_key)
        self.resolver = Direct115Resolver(config.cookie_115)
        self.subtitles = SubtitleBackfiller(proxy=config.proxy_host)
        self.intro_skip = IntroSkipper(self.emby, store=self.store, proxy=config.proxy_host)
        self.llm_parser = LlmFallbackParser(config, store=self.store)
        self.watch_steward = WatchSteward(self)
        self.assistant = CursorStewardAssistant(self)
        self._quota_cache: tuple[float, dict] = (0.0, {})
        self._funnel_cache: tuple[float, list[dict]] = (0.0, [])
        self._airing_warming = False
        self._patch_subtitle_direct_url()

    def _patch_subtitle_direct_url(self) -> None:
        """本容器已经有 115 Cookie，下载外挂字幕优先直接签 115 直链拉取，省去经外部 HTTP 跳转回环。"""
        original_sub_url = anime_jobs._subtitle_url
        cookie = self.cfg.cookie_115

        def direct_or_lan(job_cfg: JobConfig, pickcode: str, filename: str) -> str:
            if cookie and "UID=" in cookie and pickcode:
                try:
                    from p115client import P115Client

                    client = getattr(self, "_sub_p115", None)
                    if client is None:
                        client = P115Client(cookie, app="android")
                        self._sub_p115 = client
                    signed = str(client.download_url(pickcode.strip().lower(), user_agent=_SUB_DOWNLOAD_UA, app="android"))
                    if signed:
                        return signed
                except Exception as exc:
                    log.debug("字幕直签回退 LAN 跳转：%s", exc)
            return original_sub_url(job_cfg, pickcode, filename)

        anime_jobs._subtitle_url = direct_or_lan

    def start_background_loops(self) -> None:
        saved_keys = self.store.get_kv("known_sub_keys")
        if isinstance(saved_keys, list):
            self._known_sub_keys = set(str(x) for x in saved_keys)

        for name, target in (
            ("anime115-sub-watch", self._sub_watch_loop),
            ("anime115-organize-loop", self._organize_loop),
            ("anime115-daily-loop", self._daily_cron_loop),
            ("anime115-airing-watch", self._airing_watch_loop),
            ("anime115-watch-steward", self._watch_steward_loop),
            ("anime115-dead-healer", self._dead_healer_loop),
            ("anime115-missing-hunter", self._missing_hunter_loop),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        log.info(
            "Anime115 独立服务已启动：订阅轮询=%ds，高频整理=%ds，空闲整理=%ds，抢更=%ds，死种自愈=%sh，观影感知=%s，模型=%s，多源=%s",
            self.cfg.sub_poll_seconds,
            self.cfg.fast_organize_seconds,
            self.cfg.idle_organize_seconds,
            self.cfg.airing_poll_seconds,
            self.cfg.dead_seed_hours if self.cfg.auto_heal_enabled else "off",
            self.cfg.watch_steward_enabled,
            self.cfg.llm_model,
            ",".join(self.cfg.sources),
        )

    def stop(self) -> None:
        self.cancel.set()
        self.wake_watch.set()
        self.wake_organize.set()
        self.mp.close()
        self.tmdb.close()
        self.sources.close()
        self.subtitles.close()
        self.intro_skip.close()

    def trigger_webhook(self) -> None:
        """收到 MP Webhook 时 0ms 唤醒订阅增量检查。"""
        self.wake_watch.set()

    def _build_job_config(
        self,
        season_caps: dict | None = None,
        max_submit: int | None = None,
        organize_backoff: bool | None = None,
        turbo_hashes: set[str] | None = None,
        shows: list[Show] | None = None,
        reverse_offsets: dict | None = None,
    ) -> JobConfig:
        prefer = [s.strip() for s in self.cfg.fansub_prefer.split(",") if s.strip()]
        roots = [
            line.strip()
            for line in self.cfg.flatten_roots.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        # 与 AV 仓库一致：按 strm_use_lan 选择写入模板，strm_for 固定传 public 让 anime_jobs 直接使用该模板
        chosen_template = choose_strm_template(self.cfg.play_base, self.cfg.play_base_lan, self.cfg.strm_use_lan)
        rev_map = reverse_offsets
        if rev_map is None and shows and season_caps and self.tmdb.api_key:
            try:
                rev_map = self.tmdb.build_reverse_offsets(shows, season_caps)
            except Exception:
                rev_map = {}
        rev_map = rev_map or {}
        return JobConfig(
            dry_run=self.cfg.dry_run,
            storage="cookie",
            offline_root=self.cfg.offline_dir,
            mount_prefix=self.cfg.mount_prefix,
            library_root=self.cfg.library_root,
            flatten_roots=roots,
            flatten_apply=self.cfg.flatten_apply,
            flatten_max_moves=self.cfg.flatten_max_moves,
            search=SearchOptions(
                resolution=self.cfg.resolution,
                require_sub=self.cfg.require_sub,
                allow_batch=self.cfg.allow_batch,
                lookback_hours=self.cfg.lookback_hours,
                min_episode_mb=self.cfg.min_episode_mb,
                max_episode_gb=self.cfg.max_episode_gb,
                max_pack_gb=self.cfg.max_pack_gb,
                fansub_prefer=prefer,
                season_caps=season_caps or {},
                reverse_season_offsets=rev_map,
            ),
            offline_gap_seconds=self.cfg.offline_gap_seconds,
            max_submit_per_run=max_submit or self.cfg.max_submit_per_run,
            move_gap_seconds=self.cfg.move_gap_seconds,
            min_episode_mb=self.cfg.min_episode_mb,
            strm_root=self.cfg.strm_root,
            play_base=chosen_template,
            play_base_lan=self.cfg.play_base_lan,
            strm_for="public",
            public_hosts=self.cfg.public_hosts,
            skip_owned=self.cfg.skip_owned,
            subtitle_enabled=self.cfg.subtitle_enabled,
            organize_backoff=self.cfg.organize_backoff if organize_backoff is None else organize_backoff,
            turbo_hashes=set(turbo_hashes or ()),
            season_caps=season_caps or {},
            reverse_season_offsets=rev_map,
            llm_episode_parser=self.llm_parser.parse_episode_filename if self.llm_parser.configured else None,
            llm_folder_matcher=self.llm_parser.match_existing_folder if self.llm_parser.configured else None,
        )

    def _session(self) -> CookieSession:
        return CookieSession(self.cfg.cookie_115, self.cancel)

    def _report(self, patch: dict) -> None:
        self._progress = advance(self._progress, patch)
        try:
            self.store.set_kv("progress", self._progress)
        except Exception:
            pass

    def _write_last_run_file(self, summary: dict) -> None:
        try:
            out = Path(self.cfg.data_dir) / "last-run.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    def _run_guarded(self, kind: str, fn, wait_lock: bool = False) -> dict:
        acquired = self._job_lock.acquire(blocking=wait_lock, timeout=30 if wait_lock else -1) if wait_lock else self._job_lock.acquire(blocking=False)
        if not acquired:
            return {"ok": False, "error": "已有任务在运行", "job": kind}
        started_wall = time.time()
        prev_progress = dict(self._progress or {})
        try:
            log.info("任务 [%s] 开始", kind)
            payload = fn()
            payload["job"] = kind
            payload["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            payload["elapsed_s"] = round(time.time() - started_wall, 2)
            # 后台周期性空轮询（如 airing_turbo / auto_healer / auto_missing）无报错且无实际产出时，
            # 既不挤占 runs 历史表，也把中途被改成 running 的状态栏原样还原（防止卡在「状态：进行中」）
            if _is_silent_noop_run(payload):
                if prev_progress.get("phase") == "running":
                    prev_progress = advance(prev_progress, {"phase": "done"})
                self._progress = prev_progress
                try:
                    self.store.set_kv("progress", self._progress)
                except Exception:
                    pass
                log.info("任务 [%s/%s] 完成（耗时 %.1fs，无新产出）", kind, payload.get("trigger"), payload["elapsed_s"])
                return payload
            done_patch: dict = {
                "job": kind,
                "phase": "done" if payload.get("ok") else "failed",
                "dry_run": bool(payload.get("dry_run", self.cfg.dry_run)),
            }
            if kind == "fill_missing":
                scanned = int(payload.get("scanned_shows") or 0)
                done_patch.update(
                    {
                        "index": scanned,
                        "total": scanned,
                        "healed_strms": int(payload.get("healed_strms") or 0),
                        "submitted": len(payload.get("submitted") or []),
                        "skipped": len(payload.get("notes") or []),
                        "current": "",
                        "result": "",
                    }
                )
            elif kind == "heal":
                checked = int(payload.get("checked") or 0)
                done_patch.update(
                    {
                        "index": checked,
                        "total": checked,
                        "dead_cleared": int(payload.get("cleared") or payload.get("dead_found") or 0),
                        "resubmitted": int(payload.get("resubmitted") or 0),
                        "skipped": int(payload.get("skipped") or 0),
                        "current": "",
                        "result": "",
                    }
                )
            elif kind == "subtitles":
                scanned = int(payload.get("scanned") or 0)
                done_patch.update(
                    {
                        "index": scanned,
                        "total": scanned,
                        "downloaded": int(payload.get("downloaded") or 0),
                        "skipped": int(payload.get("skipped") or 0),
                        "failed": int(payload.get("failed") or 0),
                        "current": "",
                        "result": "",
                    }
                )
            elif kind == "intro_skip":
                scanned = int(payload.get("scanned") or 0)
                done_patch.update(
                    {
                        "index": scanned,
                        "total": scanned,
                        "synced": int(payload.get("synced") or 0),
                        "skipped": int(payload.get("skipped") or 0),
                        "failed": int(payload.get("failed") or 0),
                        "current": "",
                        "result": "",
                    }
                )
            self._report(done_patch)
            summary = self.store.record_run(payload)
            summary["elapsed_s"] = payload["elapsed_s"]
            self._write_last_run_file(summary)
            log.info("任务 [%s] 完成（耗时 %.1fs）：ok=%s", kind, payload["elapsed_s"], payload.get("ok"))
            return payload
        except JobStopped:
            self._report({"job": kind, "phase": "failed", "dry_run": self.cfg.dry_run, "result": "已停止"})
            payload = {"ok": False, "job": kind, "error": "已停止", "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            summary = self.store.record_run(payload)
            self._write_last_run_file(summary)
            return payload
        except Exception as exc:
            log.exception("任务 [%s] 异常：%s", kind, exc)
            self._report({"job": kind, "phase": "failed", "dry_run": self.cfg.dry_run, "result": "失败"})
            payload = {"ok": False, "job": kind, "error": str(exc), "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            summary = self.store.record_run(payload)
            self._write_last_run_file(summary)
            return payload
        finally:
            self._job_lock.release()

    def run_shows_now(self, shows: list[Show], season_caps: dict, trigger: str = "daily", skipped_notes: list[dict] | None = None) -> dict:
        """针对给定番剧列表立刻执行多源并发搜片 + 115 离线提交。"""
        def _exec() -> dict:
            if not shows:
                return {"ok": True, "dry_run": self.cfg.dry_run, "picks": [], "submitted": [], "notes": skipped_notes or [], "trigger": trigger}
            seen = self.store.load_seen()
            moment = datetime.now().astimezone()
            job_cfg = self._build_job_config(season_caps=season_caps, shows=shows)
            job_cfg.search.bounds_of = self.tmdb.bounds_factory(moment)
            session = self._session()
            try:
                result = run_daily(
                    shows,
                    session,
                    lambda s: self.sources.search_show(s, cancel=self.cancel),
                    seen,
                    moment,
                    job_cfg,
                    report=self._report,
                    owned_session=session,
                    fallback_session=None,
                )
            finally:
                session.close()
            result["trigger"] = trigger
            result["anime_count"] = len(shows)
            if skipped_notes:
                result["notes"] = skipped_notes + (result.get("notes") or [])
            persist = result.pop("persist", False)
            submitted = result.get("submitted") or []
            if not result.get("dry_run") and (result.get("ok") or persist):
                self.store.save_seen(seen)
                if submitted:
                    new_tasks = [new_task(row, result.get("inbox") or "", moment) for row in submitted]
                    self.store.save_tasks(new_tasks)
                    # 仅记录本轮新提交的 infohash 进入加速豁免集，避免唤醒已退避的老任务陪跑
                    self._turbo_hashes.update(
                        str(t.get("infohash") or "").strip().lower()
                        for t in new_tasks
                        if t.get("infohash")
                    )
                    self._turbo_until = time.monotonic() + self.cfg.fast_organize_window_seconds
                    self.wake_organize.set()
            return result

        return self._run_guarded("daily", _exec, wait_lock=(trigger == "new_subscribe"))

    def _merged_cap_overrides(self) -> str:
        base = (self.cfg.season_cap_overrides or "").strip()
        dyn = self.store.get_kv("dynamic_season_caps")
        if not isinstance(dyn, dict) or not dyn:
            return base
        extra = [f"{k}={v}" for k, v in dyn.items() if k and v]
        return "\n".join([x for x in [base, *extra] if x])

    def set_dynamic_season_cap(self, show_name: str, season: int, cap: int) -> dict:
        name = (show_name or "").strip()
        if not name or int(season or 0) <= 0 or int(cap or 0) <= 0:
            return {"ok": False, "error": "参数无效：需提供番名、正整数季号与集数上限"}
        dyn = self.store.get_kv("dynamic_season_caps")
        if not isinstance(dyn, dict):
            dyn = {}
        key = f"{name}|{int(season)}"
        dyn[key] = int(cap)
        self.store.set_kv("dynamic_season_caps", dyn)
        self._funnel_cache = (0.0, [])
        return {"ok": True, "override": f"{key}={int(cap)}", "total_overrides": len(dyn)}

    def execute_daily(self, trigger: str = "manual") -> dict:
        shows, skipped, caps, raw_rows = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
        if raw_rows:
            from .mp_watcher import sub_key

            self._known_sub_keys = {sub_key(r) for r in raw_rows}
            self.store.set_kv("known_sub_keys", sorted(self._known_sub_keys))
        res = self.run_shows_now(shows, caps, trigger=trigger, skipped_notes=skipped)
        self._funnel_cache = (0.0, [])
        return res

    def execute_organize(self) -> dict:
        def _exec() -> dict:
            tasks = self.store.load_tasks(active_only=False)
            seen = self.store.load_seen()
            shows, _, caps, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
            in_turbo = time.monotonic() < self._turbo_until
            if not in_turbo and self._turbo_hashes:
                self._turbo_hashes.clear()
            if in_turbo and self._turbo_hashes:
                # 精确豁免本窗口内刚提交的新任务，老卡死任务继续遵守各自退避时间戳
                job_cfg = self._build_job_config(
                    season_caps=caps,
                    shows=shows,
                    organize_backoff=self.cfg.organize_backoff,
                    turbo_hashes=self._turbo_hashes,
                )
            else:
                job_cfg = self._build_job_config(
                    season_caps=caps,
                    shows=shows,
                    organize_backoff=False if in_turbo else self.cfg.organize_backoff,
                )
            session = self._session()
            try:
                result = run_organize(tasks, session, job_cfg, report=self._report, seen=seen)
            finally:
                session.close()
            changed = result.pop("seen_changed", False)
            persist = result.pop("persist", False)
            if not result.get("dry_run") and (result.get("ok") or persist):
                self.store.save_tasks(tasks)
                if changed:
                    self.store.save_seen(seen)
            moves = result.get("moves") or []
            wrote = any(
                isinstance(m, dict) and m.get("action") in {"move", "strm"} and not m.get("error") and not m.get("strm_error")
                for m in moves
            )
            if self.cfg.subtitle_enabled and not result.get("dry_run") and moves:
                sub_hits = self._backfill_new_strms(moves)
                if sub_hits:
                    result["subtitles_backfilled"] = sub_hits
                    wrote = True
            self._handle_emby(result, wrote)
            # 若整理期间有新订阅等待锁，整理一结束立即 0ms 唤醒订阅监控线程补搜
            self.wake_watch.set()
            return result

        return self._run_guarded("organize", _exec)

    def _alias_lookup(self, show_name: str) -> list[str]:
        """从 MP 订阅与 TMDB 缓存中提取番剧别名，提升外挂字幕匹配率。"""
        try:
            shows, _, _, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
            for s in shows:
                if s.keyword == show_name or show_name in s.aliases:
                    if s.aliases:
                        return list(s.aliases)
                    if s.tmdb_id:
                        return self.tmdb.aliases_of(s)
        except Exception:
            pass
        return []

    def show_meta_lookup(self, show_name: str, season: int = 1) -> tuple[int, list[str]]:
        """返回 (tmdb_id, aliases) 供片头片尾跳过引擎精确映射季与 MAL ID。"""
        try:
            shows, _, _, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
            fallback_tmdb = 0
            fallback_aliases: list[str] = []
            for s in shows:
                if s.keyword == show_name or show_name in s.aliases:
                    aliases = list(s.aliases) if s.aliases else (self.tmdb.aliases_of(s) if s.tmdb_id else [])
                    if int(s.season or 1) == int(season or 1):
                        return int(s.tmdb_id or 0), aliases
                    if not fallback_tmdb and s.tmdb_id:
                        fallback_tmdb = int(s.tmdb_id)
                        fallback_aliases = aliases
            return fallback_tmdb, fallback_aliases
        except Exception:
            return 0, []

    def _backfill_new_strms(self, moves: list[dict]) -> int:
        """为本轮整理新落盘且缺少内嵌/115字幕的纯生肉 .strm 自动补全外挂中文字幕。"""
        candidates: list[Path] = []
        for m in moves:
            if not isinstance(m, dict):
                continue
            if m.get("strm"):
                candidates.append(Path(str(m["strm"])))
            for it in m.get("items") or []:
                if isinstance(it, dict) and it.get("strm"):
                    candidates.append(Path(str(it["strm"])))
        hits = 0
        for p in candidates:
            if not p.is_file() or not needs_external_subtitle(p):
                continue
            show_name = p.parent.parent.name.split(" (")[0].strip() if p.parent.name.lower().startswith("season") else p.parent.name
            res = self.subtitles.backfill_path(p, aliases=tuple(self._alias_lookup(show_name)))
            if res.get("action") == "written":
                hits += 1
        return hits

    def execute_subtitles(self, root: str = "", force: bool = False, limit: int = 200) -> dict:
        """扫描本地 strm 目录，为缺少中文字幕的生肉/BDRip 批量补全外挂字幕并刷新 Emby。"""
        def _exec() -> dict:
            result = self.subtitles.backfill_root(
                self.cfg.strm_root,
                root_subpath=root,
                alias_lookup=self._alias_lookup,
                dry_run=self.cfg.dry_run,
                force=force,
                limit=limit,
            )
            wrote = not result.get("dry_run") and int(result.get("written") or 0) > 0
            self._handle_emby(result, wrote)
            return result

        return self._run_guarded("subtitles", _exec)

    def execute_flatten(self) -> dict:
        def _exec() -> dict:
            session = self._session()
            try:
                return run_flatten(session, self._build_job_config(), report=self._report)
            finally:
                session.close()

        return self._run_guarded("flatten", _exec)

    def execute_strm(self, root: str = "") -> dict:
        def _exec() -> dict:
            session = self._session()
            try:
                result = run_strm(session, self._build_job_config(), root, report=self._report)
            finally:
                session.close()
            wrote = not result.get("dry_run") and int(result.get("written") or 0) > 0
            self._handle_emby(result, wrote)
            return result

        return self._run_guarded("strm", _exec)

    def execute_split(self, root: str = "") -> dict:
        def _exec() -> dict:
            _, _, caps, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
            session = self._session()
            try:
                result = run_split(session, self._build_job_config(season_caps=caps), root, report=self._report)
            finally:
                session.close()
            wrote = not result.get("dry_run") and int(result.get("moved") or 0) > 0
            self._handle_emby(result, wrote)
            return result

        return self._run_guarded("split", _exec)

    def execute_intro_skip(self, root: str = "", force: bool = False, limit: int = 150) -> dict:
        """为媒体库内缺少片头片尾标记的番剧写入 Emby Skip Intro 章节。"""
        def _exec() -> dict:
            return self.intro_skip.sync_episodes(
                self.cfg.emby_library,
                root_filter=root,
                show_meta_of=self.show_meta_lookup,
                dry_run=self.cfg.dry_run,
                force=force,
                limit=limit,
            )

        return self._run_guarded("intro_skip", _exec)

    def execute_fill_missing(
        self,
        *,
        show_filter: str = "",
        season_filter: int = 0,
        allow_raw_fallback: bool = True,
        max_shows: int = 12,
        max_submit: int | None = None,
        trigger: str = "fill_missing",
    ) -> dict:
        """执行缺集定向猎手：TMDB 已播校准 -> 假已入库解锁 -> 全 5 源缺集深搜 -> 中字优先/BDRip 降级 -> 115 离线提交。"""
        def _exec() -> dict:
            return run_missing_hunter(
                self,
                show_filter=show_filter,
                season_filter=season_filter,
                allow_raw_fallback=allow_raw_fallback,
                max_shows=max_shows,
                max_submit=max_submit,
                trigger=trigger,
            )

        return self._run_guarded("fill_missing", _exec)

    def execute_heal(
        self,
        *,
        dead_seed_hours: float | None = None,
        target_hashes: set[str] | None = None,
        regrab: bool = True,
        trigger: str = "manual",
    ) -> dict:
        """死种自愈主流程：扫描 0% 超时/报错死种 -> 从 115 删除 -> 拉黑旧 Hash -> 释放锁后立即换源重抓。"""
        hours = float(dead_seed_hours if dead_seed_hours is not None else self.cfg.dead_seed_hours)

        def _exec() -> dict:
            tasks = self.store.load_tasks(active_only=False)
            seen = self.store.load_seen()
            session = self._session()
            try:
                res = heal_dead_seeds(
                    tasks,
                    seen,
                    session,
                    dead_seed_hours=hours,
                    target_hashes=target_hashes,
                    dry_run=self.cfg.dry_run,
                )
            finally:
                session.close()
            res["trigger"] = trigger
            changed = res.pop("changed", False)
            if changed and not self.cfg.dry_run:
                self.store.save_tasks(tasks)
                self.store.save_seen(seen)
            return res

        heal_res = self._run_guarded("heal", _exec)
        affected = heal_res.get("affected_shows") or []
        if regrab and not self.cfg.dry_run and heal_res.get("ok") and affected:
            try:
                all_shows, _, caps, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
            except Exception:
                all_shows, caps = [], {}
            to_grab: list[Show] = []
            for item in affected:
                sname = str(item.get("show") or "").strip()
                snum = int(item.get("season") or 1)
                if not sname:
                    continue
                matched = next(
                    (s for s in all_shows if (s.keyword == sname or sname in s.aliases) and int(s.season or 1) == snum),
                    None,
                )
                if matched is None:
                    base_show = next((s for s in all_shows if s.keyword == sname or sname in s.aliases), None)
                    if base_show is not None:
                        matched = dc_replace(
                            base_show,
                            aliases=[a for a in base_show.aliases if not a.startswith("season=")],
                            season=snum,
                        )
                to_grab.append(matched or Show(keyword=sname, season=snum))
            if to_grab:
                regrab_res = self.run_shows_now(to_grab, caps, trigger="dead_seed_heal")
                heal_res["regrab"] = {
                    "ok": regrab_res.get("ok"),
                    "submitted": len(regrab_res.get("submitted") or []),
                    "picks": regrab_res.get("submitted") or [],
                }
        self._funnel_cache = (0.0, [])
        return heal_res

    def grab_single_show(
        self,
        show_name: str,
        *,
        season: int = 1,
        episode: int = 0,
        switch_source: bool = False,
        trigger: str = "manual",
    ) -> dict:
        """手动或由管家触发单番搜片；若 switch_source=True 则先拉黑该剧/该集未完成旧种再换源重搜。"""
        name = (show_name or "").strip()
        if not name:
            return {"ok": False, "error": "番剧名称不能为空"}
        s_no = max(1, int(season or 1))
        ep_no = max(0, int(episode or 0))

        if switch_source and not self.cfg.dry_run:
            tasks = self.store.load_tasks(active_only=True)
            seen = self.store.load_seen()
            candidate_hashes: set[str] = set()
            for t in tasks:
                if str(t.get("show") or "") == name and int(t.get("season") or 1) == s_no:
                    if ep_no <= 0 or int(t.get("episode") or 0) in {0, ep_no}:
                        ih = str(t.get("infohash") or "").strip().lower()
                        if ih:
                            candidate_hashes.add(ih)
            if ep_no > 0:
                ep_key = f"{name}|{s_no}|{ep_no}"
                prev_ih = str((seen.get("episodes") or {}).get(ep_key) or "").strip().lower()
                if prev_ih:
                    prev_row = (seen.get("hashes") or {}).get(prev_ih)
                    if isinstance(prev_row, dict) and prev_row.get("status") != "moved":
                        prev_row["status"] = "dead_seed"
                        self.store.save_seen(seen)
            if candidate_hashes:
                self.execute_heal(target_hashes=candidate_hashes, regrab=False, trigger="switch_source")

        try:
            all_shows, _, caps, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
        except Exception:
            all_shows, caps = [], {}

        target = next(
            (s for s in all_shows if (s.keyword == name or name.lower() == s.keyword.lower() or name in s.aliases) and int(s.season or 1) == s_no),
            None,
        )
        if target is None:
            base = next((s for s in all_shows if name.lower() in s.keyword.lower() or name in s.aliases), None)
            if base is not None:
                target = dc_replace(base, season=s_no)
        if target is None:
            target = Show(keyword=name, season=s_no)

        res = self.run_shows_now([target], caps, trigger=trigger)
        self._funnel_cache = (0.0, [])
        return res

    def task_action(self, infohash_prefix: str, action: str) -> dict:
        """队列单任务救援操作：switch_source / retry_now / archive。"""
        prefix = (infohash_prefix or "").strip().lower()
        act = (action or "").strip().lower()
        if len(prefix) < 6:
            return {"ok": False, "error": "infohash 过短"}
        tasks = self.store.load_tasks(active_only=False)
        matched = [t for t in tasks if str(t.get("infohash") or "").lower().startswith(prefix)]
        if not matched:
            return {"ok": False, "error": f"找不到任务：{prefix}"}
        task = matched[0]
        full_ih = str(task.get("infohash") or "").lower()

        if act == "switch_source":
            return self.execute_heal(target_hashes={full_ih}, regrab=True, trigger="ui_switch")
        if act == "retry_now":
            task.pop("next_organize_at", None)
            task.pop("organize_backoff_count", None)
            task.pop("pack_miss_count", None)
            if task.get("status") in {"dead_seed", "archived", "no_pack"}:
                task["status"] = "submitted"
            self.store.save_tasks([task])
            self._turbo_hashes.add(full_ih)
            self._turbo_until = max(self._turbo_until, time.monotonic() + 180)
            self.wake_organize.set()
            return {"ok": True, "action": "retry_now", "infohash": full_ih}
        if act == "archive":
            task["status"] = "archived"
            task["organize_reason"] = "手动归档忽略"
            task.pop("next_organize_at", None)
            if task.get("strm_status") == "failed":
                task.pop("strm_status", None)
            self.store.save_tasks([task])
            return {"ok": True, "action": "archive", "infohash": full_ih}
        return {"ok": False, "error": f"未知操作：{act}"}

    def check_subscriptions_once(self) -> dict:
        """检查一次 MP 订阅增量；若有新动漫订阅，立即只搜新番并触发加速整理。"""
        try:
            new_shows, current_keys, caps = self.watcher.detect_new_anime(
                self._known_sub_keys,
                watchlist=self.cfg.watchlist,
                cap_overrides=self._merged_cap_overrides(),
            )
        except Exception as exc:
            log.warning("轮询 MoviePilot 订阅失败：%s", exc)
            return {"ok": False, "error": str(exc)}

        first_init = self._known_sub_keys is None
        if first_init:
            self._known_sub_keys = current_keys
            self.store.set_kv("known_sub_keys", sorted(current_keys))
            log.info("已建立 MoviePilot 订阅基线，共 %d 条订阅", len(current_keys))
            return {"ok": True, "initialized": True, "total_subscriptions": len(current_keys), "new_anime": []}

        if not new_shows:
            self._known_sub_keys = current_keys
            self.store.set_kv("known_sub_keys", sorted(current_keys))
            return {"ok": True, "total_subscriptions": len(current_keys), "new_anime": []}

        # 同剧同季去重（例如 MP 同时添加了 S0/S1 映射到同一季）
        deduped: list[Show] = []
        seen_pair: set[tuple[str, int]] = set()
        for s in new_shows:
            pair = (s.keyword, int(s.season or 1))
            if pair not in seen_pair:
                seen_pair.add(pair)
                deduped.append(s)

        names = [f"{s.keyword} (S{s.season or 1:02d})" for s in deduped]
        log.info("检测到新动漫订阅 %s，立即启动极速搜片！", ", ".join(names))
        res = self.run_shows_now(deduped, caps, trigger="new_subscribe")
        if not res.get("ok") and res.get("error") == "已有任务在运行":
            # 不提前推进 _known_sub_keys，等正在运行的整理释放锁后立即自动重试，绝不漏单
            log.info("当前有任务占用锁，新订阅 %s 保留待重试（整理完成后自动 0ms 唤醒）", ", ".join(names))
            return {"ok": False, "deferred": True, "new_anime": names, "run": res}

        self._known_sub_keys = current_keys
        self.store.set_kv("known_sub_keys", sorted(current_keys))
        return {"ok": True, "new_anime": names, "run": res}

    def _handle_emby(self, payload: dict, wrote: bool) -> None:
        if payload.get("dry_run") or not self.cfg.refresh_emby or not wrote:
            return
        payload["emby"] = self.emby.refresh_library(self.cfg.emby_library)
        log.info("Emby：%s", payload["emby"])
        paths = []
        for item in payload.get("moves") or []:
            if not isinstance(item, dict) or item.get("action") not in {"move", "strm"} or item.get("error"):
                continue
            if item.get("strm"):
                paths.append(str(item["strm"]))
            for ep in item.get("episodes") or []:
                if isinstance(ep, dict) and not ep.get("error") and ep.get("strm"):
                    paths.append(str(ep["strm"]))
        if paths:
            self.emby.start_prewarm(self.cfg.emby_library, paths, cancel=self.cancel)
            if self.cfg.intro_skip_enabled and self.emby.configured:
                target_set = set(paths)

                def _delayed_intro():
                    if self.cancel.wait(28):
                        return
                    try:
                        intro_res = self.intro_skip.sync_episodes(
                            self.cfg.emby_library,
                            target_paths=target_set,
                            show_meta_of=self.show_meta_lookup,
                            limit=len(target_set) + 4,
                        )
                        if int(intro_res.get("written") or 0) > 0:
                            log.info("已为 %d 集新入库番剧自动写入 Emby 片头/片尾跳过标记", intro_res["written"])
                    except Exception as exc:
                        log.debug("自动写入新集片头跳过失败：%s", exc)

                threading.Thread(target=_delayed_intro, name="anime115-intro-new", daemon=True).start()
        self._funnel_cache = (0.0, [])

    def execute_backup(self) -> dict:
        """执行一次 WAL 安全的 SQLite 在线热备份并滚动清理旧快照。"""
        res = self.store.backup_db(Path(self.cfg.data_dir) / "backup", keep=self.cfg.backup_keep)
        if res.get("ok"):
            self.store.set_kv("last_backup_day", datetime.now().strftime("%Y-%m-%d"))
            log.info("SQLite 热备份完成：%s (%d bytes, kept=%d)", res["path"], res["bytes"], res["kept"])
        return res

    def check_airing_once(self) -> dict:
        """按 TMDB 放送时间表抢更：仅对今日/昨日刚开播且尚未入库的订阅番剧做精准多源检索。"""
        try:
            shows, _, caps, _ = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
        except Exception as exc:
            log.warning("抢更检查读取订阅失败：%s", exc)
            return {"ok": False, "error": str(exc)}

        seen = self.store.load_seen()
        seen_eps = seen.get("episodes") or {}
        seen_hashes = seen.get("hashes") or {}
        due_shows: list[Show] = []
        due_labels: list[str] = []
        moment = datetime.now().astimezone()

        for show in shows:
            if not show.tmdb_id:
                continue
            airing_pairs = self.tmdb.airing_episodes_today(show.tmdb_id, moment)
            if not airing_pairs:
                continue
            missing = []
            for s_no, ep_no in airing_pairs:
                resolved_s, resolved_ep = _resolve_episode(
                    show.keyword, s_no, show.season or s_no, ep_no, caps
                )
                if show.season and resolved_s != show.season:
                    continue
                candidate_keys = [f"{show.keyword}|{resolved_s}|{resolved_ep}"]
                if (resolved_s, resolved_ep) != (s_no, ep_no):
                    candidate_keys.append(f"{show.keyword}|{s_no}|{ep_no}")
                already_seen = False
                for ep_key in candidate_keys:
                    prev_hash = seen_eps.get(ep_key, "")
                    prev = seen_hashes.get(prev_hash, {}) if prev_hash else {}
                    if prev and prev.get("status") not in ("failed", "no_pack", "empty_pack", "dead_seed"):
                        already_seen = True
                        break
                if already_seen:
                    continue
                if (resolved_s, resolved_ep) not in missing:
                    missing.append((resolved_s, resolved_ep))
            if missing:
                due_shows.append(show)
                due_labels.append(f"{show.keyword} ({','.join(f'S{s:02d}E{e:02d}' for s, e in missing)})")

        if not due_shows:
            return {"ok": True, "airing_due": [], "submitted": 0}

        log.info("放送时间表抢更命中 %d 部番剧：%s", len(due_shows), ", ".join(due_labels))
        res = self.run_shows_now(due_shows, caps, trigger="airing_turbo")
        return {"ok": bool(res.get("ok")), "airing_due": due_labels, "run": res}

    def _airing_watch_loop(self) -> None:
        # 启动后稍等 90 秒再首次检查，避免与启动首轮整理抢锁
        if self.cancel.wait(90):
            return
        while not self.cancel.is_set():
            try:
                self.check_airing_once()
            except Exception as exc:
                log.warning("放送时间表抢更异常：%s", exc)
            if self.cancel.wait(self.cfg.airing_poll_seconds):
                break

    def _sub_watch_loop(self) -> None:
        while not self.cancel.is_set():
            self.check_subscriptions_once()
            self.wake_watch.wait(self.cfg.sub_poll_seconds)
            self.wake_watch.clear()

    def _organize_loop(self) -> None:
        # 启动后如果已有到期的待整理积压任务，5 秒后先跑一轮
        if self.store.due_pending_task_count() > 0:
            if not self.cancel.wait(5):
                self.execute_organize()
        while not self.cancel.is_set():
            now = time.monotonic()
            due = self.store.due_pending_task_count()
            if now < self._turbo_until and due > 0:
                wait_s = self.cfg.fast_organize_seconds
            elif due > 0:
                wait_s = min(300, self.cfg.idle_organize_seconds)
            else:
                wait_s = self.cfg.idle_organize_seconds
            self.wake_organize.wait(wait_s)
            self.wake_organize.clear()
            if self.cancel.is_set():
                break
            if self.store.due_pending_task_count() > 0 or time.monotonic() < self._turbo_until:
                self.execute_organize()

    def _daily_cron_loop(self) -> None:
        """轻量内置定时检查（含每日自动 SQLite 热备份与 daily_cron）。"""
        last_fired_minute = ""
        while not self.cancel.is_set():
            # 每日首次自动热备份（WAL 安全快照）
            today = datetime.now().strftime("%Y-%m-%d")
            if self.store.get_kv("last_backup_day") != today:
                try:
                    self.execute_backup()
                except Exception as exc:
                    log.warning("SQLite 自动热备份失败：%s", exc)
            if self.cancel.wait(20):
                break
            if not self.cfg.daily_cron:
                continue
            now = datetime.now()
            stamp = now.strftime("%Y-%m-%d %H:%M")
            if stamp == last_fired_minute:
                continue
            if _cron_matches(self.cfg.daily_cron, now):
                last_fired_minute = stamp
                self.execute_daily(trigger="cron")

    def _watch_steward_loop(self) -> None:
        if self.cancel.wait(20):
            return
        while not self.cancel.is_set():
            if self.cfg.watch_steward_enabled and self.emby.configured:
                try:
                    self.watch_steward.poll_once()
                except Exception as exc:
                    log.debug("观影感知轮询忽略：%s", exc)
            if self.cancel.wait(self.cfg.watch_poll_seconds):
                break

    def _has_heal_candidates(self) -> bool:
        """仅当队列中存在仍在等待 115 离线下载（或尚未整理检查）的任务时，才触发死种巡检翻页。"""
        for t in self.store.load_tasks(active_only=True):
            reason = str(t.get("organize_reason") or "").strip()
            if not reason or reason in {"115 离线未完成", "115 离线失败", "还没有文件"}:
                return True
        return False

    def _dead_healer_loop(self) -> None:
        if self.cancel.wait(180):
            return
        while not self.cancel.is_set():
            if (
                self.cfg.auto_heal_enabled
                and time.monotonic() >= self._turbo_until
                and self._has_heal_candidates()
            ):
                try:
                    self.execute_heal(trigger="auto_healer")
                except Exception as exc:
                    log.warning("自动死种自愈巡检异常：%s", exc)
            if self.cancel.wait(self.cfg.heal_poll_seconds):
                break

    def _next_missing_hunt_plan(self) -> tuple[int, int]:
        """自适应缺集轮转节奏：有未补过的积压番时 8 部/30 分钟，全部扫过一轮后自动降频为 6 部/2 小时。"""
        try:
            funnel = self.build_subscription_funnel()
            has_backlog = any(r.get("hunt_status") == "queued" for r in funnel)
        except Exception:
            has_backlog = False
        return (8, 1800) if has_backlog else (6, 7200)

    def _missing_hunter_loop(self) -> None:
        """后台全自动自适应 Round-Robin 缺集轮转巡检：积压期 30 分钟/8 部，常态 2 小时/6 部。"""
        if self.cancel.wait(120):
            return
        while not self.cancel.is_set():
            batch_size, sleep_s = self._next_missing_hunt_plan()
            if not self.cfg.dry_run and time.monotonic() >= self._turbo_until:
                try:
                    self.execute_fill_missing(max_shows=batch_size, trigger="auto_missing")
                except Exception as exc:
                    log.warning("后台自动缺集轮转异常：%s", exc)
                _, sleep_s = self._next_missing_hunt_plan()
            if self.cancel.wait(sleep_s):
                break

    def offline_quota_cached(self, ttl_seconds: float = 300.0) -> dict:
        """带 5 分钟内存缓存的 115 离线配额与队列总数快照，避免驾驶舱刷新频繁请求 115。"""
        cookie_ok = bool(self.cfg.cookie_115 and "UID=" in self.cfg.cookie_115)
        if not cookie_ok:
            return {"cookie_ok": False, "quota": None, "total": None, "count": None}
        now = time.monotonic()
        cached_at, cached_val = self._quota_cache
        if cached_val and (now - cached_at) < ttl_seconds:
            return cached_val
        session = self._session()
        try:
            res = session.list_offline(1)
            data = (res or {}).get("data") or {}
            snap = {
                "cookie_ok": True,
                "quota": data.get("quota"),
                "total": data.get("total"),
                "count": data.get("count"),
            }
            self._quota_cache = (now, snap)
            return snap
        except Exception:
            fallback = cached_val or {"cookie_ok": True, "quota": None, "total": None, "count": None}
            self._quota_cache = (now - ttl_seconds + 30.0, fallback)
            return fallback
        finally:
            session.close()

    def _scan_local_strm_inventory(self) -> tuple[dict[tuple[str, int], dict], list[tuple[str, str, int, set[int], int]]]:
        """毫秒级扫描本地 strm_root 各番各季已落盘集号集合（含 .strm 与实体视频）及外挂字幕数。"""
        import re
        from anime115.anime_names import _fold_keep

        inv: dict[tuple[str, int], dict] = {}
        entries: list[tuple[str, str, int, set[int], int]] = []
        root = Path(self.cfg.strm_root)
        if not root.is_dir():
            return inv, entries
        ep_re = re.compile(r"\bS(\d{1,2})E(\d{1,4})\b", re.IGNORECASE)
        media_exts = {".strm", ".mkv", ".mp4", ".avi", ".ts", ".m2ts"}
        try:
            for show_dir in root.iterdir():
                if not show_dir.is_dir():
                    continue
                show_stem = _strip_year(show_dir.name)
                folded = _fold_keep(show_stem)
                for sub in show_dir.iterdir():
                    if not sub.is_dir():
                        continue
                    m_s = re.match(r"^Season\s*(\d+)$", sub.name, re.IGNORECASE)
                    if not m_s:
                        continue
                    s_no = int(m_s.group(1))
                    eps: set[int] = set()
                    subs = 0
                    for f in sub.iterdir():
                        if not f.is_file():
                            continue
                        suf = f.suffix.lower()
                        if suf in media_exts:
                            m_ep = ep_re.search(f.stem)
                            if m_ep:
                                eps.add(int(m_ep.group(2)))
                        elif suf in SUBTITLE_EXTS:
                            subs += 1
                    for k_name in {show_stem.lower(), folded}:
                        if not k_name:
                            continue
                        bucket = inv.setdefault((k_name, s_no), {"episodes": set(), "subs": 0})
                        bucket["episodes"].update(eps)
                        bucket["subs"] += subs
                    # 兼容中英双语连写目录名（如 "神之塔 -Tower of God (2020)"），将双语两段分别建索引防漏计
                    bi_parts = re.split(r"\s*[-–—/|]\s*(?=[A-Za-z])", show_stem, maxsplit=1)
                    if len(bi_parts) == 2:
                        for part in bi_parts:
                            pf = _fold_keep(part)
                            for k_name in {part.strip().lower(), pf}:
                                if k_name and len(k_name) >= 2:
                                    bucket = inv.setdefault((k_name, s_no), {"episodes": set(), "subs": 0})
                                    bucket["episodes"].update(eps)
                                    bucket["subs"] += subs
                    if folded:
                        entries.append((show_stem, folded, s_no, eps, subs))
        except OSError:
            pass
        return inv, entries

    def build_subscription_funnel(self, ttl_seconds: float = 20.0) -> list[dict]:
        """构建订阅番剧放送周历与本地缺集漏斗（别名目录聚合 + TMDB 已播集数精准校准，零阻塞读取）。"""
        from anime115.anime_names import _fold_keep

        now = time.monotonic()
        if self._funnel_cache[1] and (now - self._funnel_cache[0]) < ttl_seconds:
            return self._funnel_cache[1]

        try:
            shows, _, caps, raw_rows = self.watcher.load_all(self.cfg.watchlist, self._merged_cap_overrides())
        except Exception:
            shows, caps, raw_rows = [], {}, []

        inv, inv_entries = self._scan_local_strm_inventory()
        airing_kv = self.store.get_kv("tmdb_airing")
        airing_shows = (airing_kv.get("shows") if isinstance(airing_kv, dict) else {}) or {}
        bounds_kv = self.store.get_kv("tmdb_season_bounds")
        today_iso = datetime.now().strftime("%Y-%m-%d")
        season_bounds = (
            (bounds_kv.get("seasons") if isinstance(bounds_kv, dict) and bounds_kv.get("day") == today_iso else {})
            or {}
        )
        resolved_kv = self.store.get_kv("tmdb_resolved_ids")
        resolved_ids = (resolved_kv.get("ids") if isinstance(resolved_kv, dict) else {}) or {}

        # 为缺少 tmdb_id 的订阅补上已缓存的反查 TMDB ID，杜绝未播出新番误报缺集
        unresolved_shows: list[Show] = []
        for s in shows:
            if not s.tmdb_id:
                kw = (s.keyword or "").strip()
                if kw in resolved_ids:
                    if int(resolved_ids.get(kw) or 0) > 0:
                        s.tmdb_id = int(resolved_ids[kw])
                elif kw:
                    unresolved_shows.append(s)

        # 若当日 TMDB 放送与季已播集数缓存尚未建立，后台异步预热一次，不阻塞当前请求
        missing_tmdb = [int(s.tmdb_id) for s in shows if s.tmdb_id and str(int(s.tmdb_id)) not in airing_shows]
        missing_bounds = [
            (int(s.tmdb_id), int(s.season or 1))
            for s in shows
            if s.tmdb_id and f"{int(s.tmdb_id)}|{int(s.season or 1)}" not in season_bounds
        ]
        if (unresolved_shows or missing_tmdb or missing_bounds) and self.tmdb.api_key and not self._airing_warming:
            self._airing_warming = True

            def _warm():
                try:
                    for s_u in unresolved_shows[:15]:
                        if self.cancel.is_set():
                            break
                        tid = self.tmdb.resolve_id_cached(s_u)
                        if tid > 0:
                            self.tmdb.airing_meta(tid)
                            self.tmdb.season_aired_bounds(tid, int(s_u.season or 1))
                    for tid in missing_tmdb[:40]:
                        if self.cancel.is_set():
                            break
                        self.tmdb.airing_meta(tid)
                    for tid, snum in missing_bounds[:60]:
                        if self.cancel.is_set():
                            break
                        self.tmdb.season_aired_bounds(tid, snum)
                    self._funnel_cache = (0.0, [])
                finally:
                    self._airing_warming = False

            threading.Thread(target=_warm, name="anime115-warm-airing", daemon=True).start()

        raw_totals: dict[tuple[str, int], int] = {}
        for r in raw_rows:
            nm = str(r.get("name") or "").strip()
            sn = int(r.get("season") or 1)
            tot = int(r.get("total_episode") or 0)
            if nm and tot > 0:
                raw_totals[(nm.lower(), sn)] = tot

        hunt_history = self.store.get_kv("missing_hunt_history")
        if not isinstance(hunt_history, dict):
            hunt_history = {}
        active_by_show: dict[tuple[str, int], int] = {}
        dead_by_show: dict[tuple[str, int], int] = {}
        for t in self.store.load_tasks(active_only=False):
            t_show = str(t.get("show") or "")
            t_season = int(t.get("season") or 1)
            t_st = str(t.get("status") or "")
            if not t_show:
                continue
            if t_st in {"pending", "submitted", "downloading"}:
                active_by_show[(t_show, t_season)] = active_by_show.get((t_show, t_season), 0) + 1
            elif t_st == "dead_seed":
                dead_by_show[(t_show, t_season)] = dead_by_show.get((t_show, t_season), 0) + 1

        out: list[dict] = []
        for s in shows:
            s_no = int(s.season or 1)
            raw_names = [s.keyword, *(s.aliases or []), *(getattr(s, "extra_aliases", None) or [])]
            candidates = {n.lower() for n in raw_names if n}
            folded_candidates = {_fold_keep(n) for n in raw_names if n and len(_fold_keep(n)) >= 3}
            owned_eps: set[int] = set()
            sub_cnt = 0
            for c in candidates | folded_candidates:
                hit = inv.get((c, s_no))
                if hit:
                    owned_eps.update(hit["episodes"])
                    sub_cnt = max(sub_cnt, int(hit["subs"]))
            # 合并因副标题/年份后缀导致的同番分裂目录（如 "落第贤者的学院无双 (2026)" vs "落第贤者的学院无双～..."）
            kw_folded = _fold_keep(s.keyword)
            if len(kw_folded) >= 4:
                for _d_stem, d_fold, d_sn, d_eps, d_subs in inv_entries:
                    if d_sn != s_no or not d_fold or len(d_fold) < 4:
                        continue
                    if d_fold == kw_folded or (
                        (d_fold.startswith(kw_folded) or kw_folded.startswith(d_fold))
                        and min(len(d_fold), len(kw_folded)) >= 5
                    ):
                        owned_eps.update(d_eps)
                        sub_cnt = max(sub_cnt, int(d_subs))

            weekday = None
            air_date_str = ""
            aired_ep_hint = 0
            future_only_hint = False
            if s.tmdb_id and str(int(s.tmdb_id)) in airing_shows:
                entries = airing_shows.get(str(int(s.tmdb_id))) or []
                valid_dates = []
                for e_row in entries:
                    if isinstance(e_row, (list, tuple)) and len(e_row) >= 3:
                        try:
                            d_obj = datetime.strptime(str(e_row[2]), "%Y-%m-%d").date()
                            valid_dates.append((d_obj, int(e_row[0]), int(e_row[1])))
                        except ValueError:
                            continue
                if valid_dates:
                    valid_dates.sort(key=lambda x: x[0])
                    latest = valid_dates[-1]
                    air_date_str = latest[0].isoformat()
                    weekday = latest[0].weekday()
                    today_d = datetime.now().date()
                    aired_now = [x for x in valid_dates if x[0] <= today_d]
                    if aired_now:
                        _, raw_s, raw_e = aired_now[-1]
                        rs, re_no = _resolve_episode(s.keyword, raw_s, s_no, raw_e, caps)
                        if rs == s_no:
                            aired_ep_hint = re_no
                    else:
                        future_only_hint = True

            # 优先采用 TMDB 单季精确已播集数，彻底杜绝将未播出的未来集算成缺集
            sb = season_bounds.get(f"{int(s.tmdb_id or 0)}|{s_no}") if s.tmdb_id else None
            sb_total = int(sb[0]) if isinstance(sb, (list, tuple)) and len(sb) >= 2 else 0
            sb_aired = int(sb[1]) if isinstance(sb, (list, tuple)) and len(sb) >= 2 else 0

            cap_val = caps.get((s.keyword, s_no)) or raw_totals.get((s.keyword.lower(), s_no)) or sb_total or 0
            if sb is not None:
                upper = min(sb_aired, cap_val) if cap_val > 0 else sb_aired
            elif aired_ep_hint > 0:
                upper = min(aired_ep_hint, cap_val) if cap_val > 0 else aired_ep_hint
            elif future_only_hint:
                upper = max(owned_eps) if owned_eps else 0
            else:
                upper = cap_val or (max(owned_eps) if owned_eps else 0)
            missing = [ep for ep in range(1, int(upper) + 1) if ep not in owned_eps] if upper > 0 else []

            active_cnt = active_by_show.get((s.keyword, s_no), 0)
            dead_cnt = dead_by_show.get((s.keyword, s_no), 0)
            hrec = hunt_history.get(f"{s.keyword}|{s_no}") if isinstance(hunt_history, dict) else None
            if not missing:
                hunt_status = "complete"
                hunt_note = ""
            elif active_cnt > 0:
                hunt_status = "active"
                hunt_note = f"队列下载/整理中（{active_cnt} 条）"
            elif dead_cnt > 0:
                hunt_status = "attention"
                hunt_note = f"存在 {dead_cnt} 条 0% 死种待换源"
            elif isinstance(hrec, dict):
                at_s = str(hrec.get("at") or "")
                found_n = int(hrec.get("torrents_found") or 0)
                picks_n = int(hrec.get("picks_selected") or 0)
                sub_n = int(hrec.get("submitted") or 0)
                heal_n = int(hrec.get("healed_strms") or 0)
                reasons = [str(x) for x in (hrec.get("reasons") or []) if x]
                hunt_status = "attention"
                if reasons:
                    hunt_note = f"{at_s} 已补但受阻：{'、'.join(reasons)}"
                elif found_n == 0:
                    hunt_note = f"{at_s} 5源搜到 0 条（可能片名/别名未命中）"
                elif picks_n == 0:
                    hunt_note = f"{at_s} 5源搜到 {found_n} 条但无有效匹配"
                else:
                    hunt_note = f"{at_s} 已补缺（新提交 {sub_n} / 云端自愈 {heal_n}），仍有残余缺集"
            else:
                hunt_status = "queued"
                hunt_note = "尚未轮到（未跑过定向补缺）"

            out.append(
                {
                    "show": s.keyword,
                    "season": s_no,
                    "tmdb_id": int(s.tmdb_id or 0),
                    "owned_count": len(owned_eps),
                    "aired_total": int(upper),
                    "target_total": int(cap_val or upper or 0),
                    "missing_episodes": missing,
                    "sub_count": sub_cnt,
                    "weekday": weekday,
                    "air_date": air_date_str,
                    "hunt_status": hunt_status,
                    "hunt_note": hunt_note,
                }
            )

        status_rank = {"attention": 0, "active": 1, "queued": 2, "complete": 3}
        out.sort(key=lambda r: (status_rank.get(r["hunt_status"], 2), r["weekday"] if r["weekday"] is not None else 9, r["show"]))
        self._funnel_cache = (now, out)
        return out

    def list_queue_tasks(self, scope: str = "active", limit: int = 50) -> list[dict]:
        now_ts = time.time()
        if scope == "active":
            rows = self.store.load_tasks(active_only=True)
        else:
            rows = self.store.load_tasks(active_only=False)
            if scope == "dead_seed":
                rows = [r for r in rows if r.get("status") == "dead_seed"]
        out: list[dict] = []
        for t in rows:
            next_at = float(t.get("next_organize_at") or 0)
            rem = max(0, int(next_at - now_ts)) if next_at > now_ts else 0
            out.append(
                {
                    "infohash": str(t.get("infohash") or ""),
                    "show": str(t.get("show") or ""),
                    "season": int(t.get("season") or 1),
                    "episode": int(t.get("episode") or 0),
                    "title": str(t.get("title") or ""),
                    "status": str(t.get("status") or "submitted"),
                    "reason": str(t.get("organize_reason") or t.get("reason") or t.get("status") or ""),
                    "backoff_remaining_s": rem,
                    "healed_at": str(t.get("healed_at") or ""),
                    "at": str(t.get("at") or ""),
                }
            )
        out.sort(key=lambda x: (x["backoff_remaining_s"], x["at"]), reverse=(scope == "dead_seed"))
        return out[: max(1, int(limit))]

    def cockpit_snapshot(self, include_shows: bool = True) -> dict:
        base = self.status_snapshot()
        intro_done = self.store.get_kv("intro_skip_done")
        base.update(
            {
                "offline_quota": self.offline_quota_cached(),
                "active_sessions": self.emby.active_anime_sessions(self.cfg.strm_root) if self.emby.configured else [],
                "watch_events": self.watch_steward.recent_events(10),
                "intro_skip_count": len(intro_done) if isinstance(intro_done, dict) else 0,
                "llm_configured": self.assistant.configured,
                "llm_model": self.cfg.llm_model,
                "queue_tasks": self.list_queue_tasks("active", limit=40),
                "dead_seed_tasks": self.list_queue_tasks("dead_seed", limit=25),
            }
        )
        if include_shows:
            base["subscriptions"] = self.build_subscription_funnel()
        return base

    def status_snapshot(self) -> dict:
        last_run = self.store.get_kv("last_run") or {}
        snap = self._progress or {}
        return {
            "ok": True,
            "service": "anime115-standalone",
            "state": snap.get("state") or format_state(snap),
            "progress": snap.get("progress") or format_progress(snap),
            "turbo_active": time.monotonic() < self._turbo_until,
            "known_subscriptions": len(self._known_sub_keys) if self._known_sub_keys is not None else 0,
            "task_counts": self.store.task_counts(),
            "pending_tasks": self.store.pending_task_count(),
            "due_tasks": self.store.due_pending_task_count(),
            "last_backup_day": self.store.get_kv("last_backup_day") or "",
            "sources": self.sources.breaker.snapshot(),
            "strm_template": choose_strm_template(self.cfg.play_base, self.cfg.play_base_lan, self.cfg.strm_use_lan),
            "last_run": last_run,
            "recent_runs": self.store.recent_runs(10),
        }


def _is_silent_noop_run(payload: dict) -> bool:
    """判断是否为可静默跳过的后台周期空轮询（无报错且无业务产出时不挤占 runs 历史表）。"""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return False
    trig = str(payload.get("trigger") or "")
    if trig == "airing_turbo":
        return not (payload.get("submitted") or [])
    if trig == "auto_healer":
        return int(payload.get("healed_count") or 0) == 0
    if trig == "auto_missing":
        return (
            int(payload.get("healed_strms") or 0) == 0
            and not (payload.get("submitted") or [])
        )
    return False


def _cron_field_matches(expr: str, value: int) -> bool:
    expr = expr.strip()
    if expr == "*":
        return True
    for part in expr.split(","):
        part = part.strip()
        if part.startswith("*/") and part[2:].isdigit():
            step = int(part[2:])
            if step > 0 and value % step == 0:
                return True
        elif "-" in part:
            lo, _, hi = part.partition("-")
            if lo.isdigit() and hi.isdigit() and int(lo) <= value <= int(hi):
                return True
        elif part.isdigit() and int(part) == value:
            return True
    return False


def _cron_matches(cron_text: str, dt: datetime) -> bool:
    parts = (cron_text or "").split()
    if len(parts) != 5:
        return False
    minute, hour, dom, month, dow = parts
    # Python weekday: Mon=0..Sun=6; cron: Sun=0 or 7, Mon=1..Sat=6
    cron_dow = (dt.weekday() + 1) % 7
    dow_ok = _cron_field_matches(dow, cron_dow) or (cron_dow == 0 and _cron_field_matches(dow, 7))
    return (
        _cron_field_matches(minute, dt.minute)
        and _cron_field_matches(hour, dt.hour)
        and _cron_field_matches(dom, dt.day)
        and _cron_field_matches(month, dt.month)
        and dow_ok
    )
