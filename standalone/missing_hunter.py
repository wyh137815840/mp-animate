"""四层缺集清零引擎（Missing-Episode Hunter）：
1. 校准并解锁假已入库（seen=moved 但本地与 115 均缺失）；
2. 调用 MultiSourceAggregator.search_missing 突破前 100 条与一级源短路，按真实缺集全 5 源定向猎捕；
3. 双轨选片：中字源优先 -> 若仍缺集则降级放行高口碑 BDRip/生肉单集或整季包（落盘后自动触发简中外挂字幕补全）；
4. 安全提交至 115 离线并唤醒 60s 极速整理窗口。
"""

from __future__ import annotations

import logging
import re
import sys
import time
from dataclasses import replace as dc_replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

from anime115.anime_dmhy import Pick, SearchOptions, Torrent, select_one  # noqa: E402
from anime115.anime_jobs import (  # noqa: E402
    _OWNED_CHECK_BUDGET,
    JobConfig,
    JobStopped,
    _OwnedIndex,
    _accepted,
    _call,
    _dated_inbox,
    _episode_blocked,
    _landed_in_cloud_download,
    _pick_row,
    _remember,
    new_task,
)
from anime115.anime_names import Show  # noqa: E402

if TYPE_CHECKING:
    from .runner import AnimeService

log = logging.getLogger("anime115.hunter")

_QUALITY_RAW_RE = re.compile(
    r"(?:vcb-studio|snow-raws|dbd-raws|moozzi2|reinforce|ank-raws|beatrice-raws|"
    r"lowpower-raws|lp-raws|nix-raws|lilith-raws|skymoon-raws|bdrip|webrip|web-dl|1080p)",
    re.IGNORECASE,
)


def pick_covered_missing(pick: Pick, missing_set: set[int]) -> set[int]:
    """返回一条候选 Pick 实际覆盖了目标缺集集合中的哪些集号。"""
    if not missing_set:
        return set()
    span = getattr(pick, "pack", None)
    if span and int(span[1]) > int(span[0]):
        return missing_set & set(range(int(span[0]), int(span[1]) + 1))
    ep = int(getattr(pick, "episode", 0) or 0)
    if ep > 0:
        return {ep} if ep in missing_set else set()
    # 无集号整季包（episode==0）：只要还有缺集即可作为整季覆盖候选
    return set(missing_set)


def unlock_false_moved_seen(
    seen: dict[str, Any],
    show_name: str,
    season: int,
    missing_episodes: list[int],
) -> int:
    """解锁 seen_episodes 中被标为 moved 但本地实际缺失的集号记录，允许换源重抓。"""
    if not isinstance(seen, dict) or not show_name or not missing_episodes:
        return 0
    episodes = seen.setdefault("episodes", {})
    hashes = seen.setdefault("hashes", {})
    unlocked = 0
    for ep in missing_episodes:
        ep_key = f"{show_name}|{int(season)}|{int(ep)}"
        prev_ih = str(episodes.get(ep_key) or "").strip().lower()
        if not prev_ih:
            continue
        prev_row = hashes.get(prev_ih)
        if isinstance(prev_row, dict) and prev_row.get("status") == "moved":
            # 解除 episode 级占位，让新源通过；旧 hash 仍保留在 hashes 中防重复抓同一失效包
            episodes.pop(ep_key, None)
            prev_row["status"] = "missing_retry"
            unlocked += 1
    return unlocked


def select_missing_picks(
    show: Show,
    torrents: list[Torrent],
    missing_episodes: list[int],
    opts_sub: SearchOptions,
    now: datetime,
    *,
    allow_raw_fallback: bool = True,
) -> tuple[list[Pick], int]:
    """双轨缺集选片：
    - 第一轨：严格 require_sub=True 优先挑中字单集/合集；
    - 第二轨：仅对第一轨未能覆盖的残余缺集，放行高口碑 BDRip/生肉单集或整季包（落盘后自动配简中外挂字幕）。
    返回 (最终选中的 Pick 列表, 其中生肉降级条数)。
    """
    missing_set = {int(e) for e in (missing_episodes or []) if int(e) > 0}
    if not missing_set or not torrents:
        return [], 0

    chosen: list[Pick] = []
    chosen_hashes: set[str] = set()
    covered: set[int] = set()

    # 第一轨：中字优先
    sub_opts = dc_replace(opts_sub, require_sub=True, allow_batch=True)
    sub_picks, _ = select_one(show, torrents, sub_opts, now)
    # 单集优先于整包，避免只缺 1 集时直接下整季大包
    sub_picks.sort(key=lambda p: (1 if (getattr(p, "pack", None) or int(p.episode or 0) == 0) else 0, -int(p.score or 0)))
    for pick in sub_picks:
        ih = (pick.torrent.infohash or "").lower()
        if ih in chosen_hashes:
            continue
        hits = pick_covered_missing(pick, missing_set - covered)
        if not hits:
            continue
        chosen.append(pick)
        chosen_hashes.add(ih)
        covered.update(hits)
        if covered >= missing_set:
            return chosen, 0

    # 第二轨：残余缺集生肉 / BDRip 降级（自动配外挂简中字幕）
    fallback_count = 0
    remaining = missing_set - covered
    if allow_raw_fallback and remaining:
        raw_candidates = [
            t for t in torrents
            if (t.infohash or "").lower() not in chosen_hashes and _QUALITY_RAW_RE.search(t.title or "")
        ]
        if raw_candidates:
            raw_opts = dc_replace(opts_sub, require_sub=False, allow_batch=True)
            raw_picks, _ = select_one(show, raw_candidates, raw_opts, now)
            raw_picks.sort(
                key=lambda p: (1 if (getattr(p, "pack", None) or int(p.episode or 0) == 0) else 0, -int(p.score or 0))
            )
            for pick in raw_picks:
                ih = (pick.torrent.infohash or "").lower()
                if ih in chosen_hashes:
                    continue
                hits = pick_covered_missing(pick, remaining)
                if not hits:
                    continue
                chosen.append(pick)
                chosen_hashes.add(ih)
                covered.update(hits)
                remaining = missing_set - covered
                fallback_count += 1
                if not remaining:
                    break

    return chosen, fallback_count


def run_missing_hunter(
    service: "AnimeService",
    *,
    show_filter: str = "",
    season_filter: int = 0,
    allow_raw_fallback: bool = True,
    max_shows: int = 12,
    max_submit: int | None = None,
    trigger: str = "fill_missing",
) -> dict[str, Any]:
    """执行一次完整的缺集定向猎手作业（含 TMDB 已播校准、假已入库解锁、5 源深搜、双轨选片与 115 提交）。"""
    shows, _, caps, _ = service.watcher.load_all(service.cfg.watchlist, service._merged_cap_overrides())
    moment = datetime.now().astimezone()
    filt = (show_filter or "").strip().lower()

    # 1) 对待排查番剧同步预热 TMDB 单季已播上限，杜绝追抓未开播未来集
    for s in shows:
        if filt and filt not in s.keyword.lower():
            continue
        if season_filter and int(s.season or 1) != int(season_filter):
            continue
        if s.tmdb_id and service.tmdb.api_key:
            try:
                service.tmdb.season_aired_bounds(int(s.tmdb_id), int(s.season or 1), moment)
            except Exception:
                pass

    funnel = service.build_subscription_funnel(ttl_seconds=0.0)
    targets = []
    for row in funnel:
        miss = row.get("missing_episodes") or []
        if not miss:
            continue
        if filt and filt not in str(row.get("show") or "").lower():
            continue
        if season_filter and int(row.get("season") or 1) != int(season_filter):
            continue
        targets.append(row)

    if not targets:
        return {
            "ok": True,
            "dry_run": service.cfg.dry_run,
            "trigger": trigger,
            "scanned_shows": 0,
            "unlocked_false_moved": 0,
            "submitted": [],
            "fallback_raw_picks": 0,
            "per_show": [],
        }

    # 优先补缺集最少的番（快速清零单集/双集缺口），再补大片缺口
    targets.sort(key=lambda r: (len(r.get("missing_episodes") or []), str(r.get("show") or "")))
    targets = targets[: max(1, int(max_shows))]

    show_map = {(s.keyword, int(s.season or 1)): s for s in shows}
    seen = service.store.load_seen()
    job_cfg: JobConfig = service._build_job_config(season_caps=caps, max_submit=max_submit)
    job_cfg.search.bounds_of = service.tmdb.bounds_factory(moment)
    submit_cap = max(1, int(max_submit or service.cfg.max_submit_per_run))

    unlocked_total = 0
    candidate_picks: list[Pick] = []
    fallback_total = 0
    per_show_log: list[dict[str, Any]] = []
    dead_hashes = {
        str(ih).strip().lower()
        for ih, row in (seen.get("hashes") or {}).items()
        if isinstance(row, dict) and row.get("status") in {"failed", "no_pack", "empty_pack", "dead_seed", "missing_retry"}
    }

    for row in targets:
        if service.cancel.is_set():
            break
        sname = str(row["show"])
        snum = int(row["season"])
        miss_eps = [int(e) for e in (row.get("missing_episodes") or [])]
        show_obj = show_map.get((sname, snum)) or Show(keyword=sname, season=snum)

        unlocked = unlock_false_moved_seen(seen, sname, snum, miss_eps)
        unlocked_total += unlocked
        if unlocked:
            dead_hashes = {
                str(ih).strip().lower()
                for ih, hrow in (seen.get("hashes") or {}).items()
                if isinstance(hrow, dict) and hrow.get("status") in {"failed", "no_pack", "empty_pack", "dead_seed", "missing_retry"}
            }

        raw_torrents = service.sources.search_missing(show_obj, miss_eps, cancel=service.cancel)
        torrents = [t for t in raw_torrents if str(t.infohash or "").strip().lower() not in dead_hashes]
        picks, fb_cnt = select_missing_picks(
            show_obj,
            torrents,
            miss_eps,
            job_cfg.search,
            moment,
            allow_raw_fallback=allow_raw_fallback,
        )
        fallback_total += fb_cnt

        # 若正则双轨后仍有未覆盖缺集，且已启用低成本 LLM 兜底解析，则批量捞回异名/缩写候选
        covered_now: set[int] = set()
        picked_hashes = {(p.torrent.infohash or "").lower() for p in picks}
        miss_set = set(miss_eps)
        for p in picks:
            covered_now.update(pick_covered_missing(p, miss_set))
        still_uncovered = sorted(miss_set - covered_now)
        llm_rescued = 0
        if still_uncovered and getattr(service, "llm_parser", None) and service.llm_parser.configured:
            leftover = [t for t in torrents if (t.infohash or "").lower() not in picked_hashes]
            for t_obj, r_sn, r_ep in service.llm_parser.rescue_missing_candidates(sname, snum, still_uncovered, leftover):
                if (t_obj.infohash or "").lower() in picked_hashes:
                    continue
                picks.append(Pick(sname, r_sn, r_ep, t_obj, 25))
                picked_hashes.add((t_obj.infohash or "").lower())
                llm_rescued += 1

        unblocked = [p for p in picks if not _episode_blocked(seen, p, moment)]
        candidate_picks.extend(unblocked)
        per_show_log.append(
            {
                "show": sname,
                "season": snum,
                "missing_count": len(miss_eps),
                "torrents_found": len(torrents),
                "picks_selected": len(unblocked),
                "raw_fallback": fb_cnt,
                "llm_rescued": llm_rescued,
                "unlocked_moved": unlocked,
            }
        )

    inbox = _dated_inbox(job_cfg, moment)
    submitted: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []

    if job_cfg.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "trigger": trigger,
            "scanned_shows": len(targets),
            "unlocked_false_moved": unlocked_total,
            "picks": [_pick_row(p) for p in candidate_picks[:submit_cap]],
            "submitted": [],
            "fallback_raw_picks": fallback_total,
            "per_show": per_show_log,
        }

    session = service._session()
    try:
        logged_in = _call(session, session.check_login)
        if not logged_in:
            return {"ok": False, "error": "115 未登录", "trigger": trigger, "submitted": [], "per_show": per_show_log}

        owned_deadline = time.monotonic() + _OWNED_CHECK_BUDGET
        owned = _OwnedIndex(session, job_cfg, deadline=owned_deadline) if job_cfg.skip_owned else None

        chosen: list[Pick] = []
        for pick in candidate_picks:
            if len(chosen) >= submit_cap:
                break
            if _episode_blocked(seen, pick, moment):
                continue
            if owned is not None:
                try:
                    if owned.has(pick) is True:
                        notes.append({"show": pick.show, "title": pick.torrent.title, "reason": "115库里已有这一集"})
                        continue
                except Exception:
                    pass
            chosen.append(pick)

        if chosen:
            folder = _call(session, lambda: session.ensure_dir(inbox))
            fileid = getattr(folder, "fileid", "") if folder is not None else ""
            if not fileid:
                return {"ok": False, "error": "建不了当天离线目录", "trigger": trigger, "submitted": [], "per_show": per_show_log}

            for idx, pick in enumerate(chosen):
                if service.cancel.is_set():
                    break
                if idx > 0:
                    session.sleep(job_cfg.offline_gap_seconds)
                if pick.torrent.infohash in (seen.get("hashes") or {}):
                    continue
                try:
                    res = _call(session, lambda m=pick.torrent.magnet, fid=fileid: session.add_offline(m, fid))
                except JobStopped:
                    break
                except Exception as exc:
                    notes.append({"show": pick.show, "title": pick.torrent.title, "reason": f"离线提交失败：{exc}"})
                    continue
                if not _accepted(res) or _landed_in_cloud_download(res):
                    notes.append({"show": pick.show, "title": pick.torrent.title, "reason": "离线未接单"})
                    continue
                _remember(seen, pick, moment, inbox)
                submitted.append(_pick_row(pick))
    finally:
        session.close()

    if unlocked_total > 0 or submitted:
        service.store.save_seen(seen)
    if submitted:
        new_tasks = [new_task(row, inbox, moment) for row in submitted]
        service.store.save_tasks(new_tasks)
        service._turbo_hashes.update(
            str(t.get("infohash") or "").strip().lower() for t in new_tasks if t.get("infohash")
        )
        service._turbo_until = time.monotonic() + service.cfg.fast_organize_window_seconds
        service.wake_organize.set()

    service._funnel_cache = (0.0, [])
    return {
        "ok": True,
        "dry_run": False,
        "trigger": trigger,
        "inbox": inbox,
        "scanned_shows": len(targets),
        "unlocked_false_moved": unlocked_total,
        "submitted": submitted,
        "fallback_raw_picks": fallback_total,
        "notes": notes,
        "per_show": per_show_log,
    }
