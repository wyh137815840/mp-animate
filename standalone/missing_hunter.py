"""五层缺集清零引擎（Missing-Episode Hunter）：
0. 云端到地自愈（115 已有片源但本地缺 .strm 时，安全扫描含嵌套合集目录并补生成标准 .strm + 原盘中文字幕，零下载秒补）；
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

import httpx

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
    _is_extra_video,
    _is_subtitle,
    _is_video_file,
    _landed_in_cloud_download,
    _list_dir,
    _pick_row,
    _play_url,
    _remember,
    _resolve_episode,
    _subtitle_url,
    commit_strm,
    new_task,
    pickcode_of,
    resolve_show_folder,
    strm_relative,
    strip_mount_prefix,
)
from anime115.anime_names import Show, parse_episode  # noqa: E402

if TYPE_CHECKING:
    from .runner import AnimeService

log = logging.getLogger("anime115.hunter")

_QUALITY_RAW_RE = re.compile(
    r"(?:vcb-studio|snow-raws|dbd-raws|moozzi2|reinforce|ank-raws|beatrice-raws|"
    r"lowpower-raws|lp-raws|nix-raws|lilith-raws|skymoon-raws|bdrip|webrip|web-dl|1080p)",
    re.IGNORECASE,
)
_SKIP_CLOUD_DIR_RE = re.compile(
    r"(?:^|[\s\[\(【（_-])(?:pv|cm|sp\d*|ova|oad|scans?|fonts?|menus?|ncop|nced|"
    r"extras?|specials?|bonus|cds?|ost|soundtrack|特典|特典映像|扫图|字体)(?:$|[\s\]\)】）_-])",
    re.IGNORECASE,
)
_SEASON_DIR_RE = re.compile(r"^Season\s*0*(\d+)$", re.IGNORECASE)


def _sub_lang_rank(name: str) -> int:
    """伴随字幕优先级：简体(3) > 简繁/通用中文(2) > 繁体(1) > 其他(0)。"""
    low = (name or "").lower()
    if any(k in low for k in (".sc.", ".scjp.", ".chs.", ".gb.", ".zh-cn.", "简体", "简日", "简中")):
        return 3
    if any(k in low for k in (".chi.", ".zh.", ".zho.", "简繁", "中字")):
        return 2
    if any(k in low for k in (".tc.", ".tcjp.", ".cht.", ".big5.", ".zh-tw.", "繁体", "繁體", "繁日")):
        return 1
    return 0


def _pick_companion_subtitle(video_name: str, sibling_nodes: list[Any]) -> Any | None:
    """在同一 115 目录下寻找与视频同名的最佳中文伴随外挂字幕。"""
    stem = Path(video_name or "").stem.casefold()
    if not stem:
        return None
    best_node = None
    best_rank = -1
    for node in sibling_nodes:
        if getattr(node, "is_dir", False):
            continue
        name = str(getattr(node, "name", "") or "")
        if not _is_subtitle(name):
            continue
        low = name.casefold()
        if not (low.startswith(stem + ".") or Path(name).stem.casefold() == stem):
            continue
        rank = _sub_lang_rank(name)
        if rank > best_rank and pickcode_of(node):
            best_rank = rank
            best_node = node
    return best_node


def heal_missing_strms_from_cloud(
    session: Any,
    job_cfg: JobConfig,
    owned: _OwnedIndex,
    show: Show,
    season: int,
    missing_episodes: list[int],
    *,
    max_depth: int = 3,
    deadline: float | None = None,
) -> dict[str, Any]:
    """第 0 层自愈：扫描 115 库内该番剧的 Season 目录（含未展平合集子目录），
    将「115 已有、本地缺 .strm」的正片直接补生成标准 .strm（及伴随中文字幕），不覆盖已有文件。
    """
    missing_set = {int(e) for e in (missing_episodes or []) if int(e) > 0}
    if not missing_set or not (job_cfg.strm_root or "").strip() or not (job_cfg.library_root or "").strip():
        return {"healed_episodes": [], "healed_strms": 0, "healed_subtitles": 0}
    library = strip_mount_prefix(job_cfg.library_root, job_cfg.mount_prefix)
    if not library or library == "/":
        return {"healed_episodes": [], "healed_strms": 0, "healed_subtitles": 0}

    # 复用 _OwnedIndex 的库根目录列表缓存，避免每部剧重复列 /动漫
    if owned._folders is None:
        try:
            items = _list_dir(session, library, deadline)
            owned._folders = [item.name for item in items if getattr(item, "is_dir", False)]
        except Exception:
            return {"healed_episodes": [], "healed_strms": 0, "healed_subtitles": 0}
    if not owned._folders:
        return {"healed_episodes": [], "healed_strms": 0, "healed_subtitles": 0}

    # 汇总候选目录：精确/年份匹配 + 去标点匹配 + 别名匹配
    cand_folders: list[str] = []
    seen_f: set[str] = set()
    for name_cand in [show.keyword, *(show.aliases or ())]:
        if not name_cand:
            continue
        for f in owned._candidate_folders(name_cand):
            if f not in seen_f:
                seen_f.add(f)
                cand_folders.append(f)
        resolved, _ = resolve_show_folder(owned._folders, name_cand)
        if resolved and resolved in owned._folders and resolved not in seen_f:
            seen_f.add(resolved)
            cand_folders.append(resolved)
    if not cand_folders:
        return {"healed_episodes": [], "healed_strms": 0, "healed_subtitles": 0}

    min_bytes = max(0, int(job_cfg.min_episode_mb or 0)) * 1024 * 1024
    caps = getattr(job_cfg, "season_caps", None) or {}
    # ep -> (priority_tuple, folder_name, video_node, companion_sub_node)
    best_by_ep: dict[int, tuple[tuple[int, int], str, Any, Any | None]] = {}

    def _walk(folder_name: str, dir_path: str, depth: int) -> None:
        if depth > max_depth:
            return
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            children = _list_dir(session, dir_path, deadline)
        except Exception:
            return
        for node in children:
            if getattr(node, "is_dir", False):
                dname = str(getattr(node, "name", "") or "")
                if depth < max_depth and not _SKIP_CLOUD_DIR_RE.search(dname):
                    _walk(folder_name, getattr(node, "path", f"{dir_path}/{dname}"), depth + 1)
                continue
            vname = str(getattr(node, "name", "") or "")
            if not _is_video_file(node) or _is_extra_video(vname):
                continue
            size = int(getattr(node, "size", 0) or 0)
            if min_bytes and size and size < min_bytes:
                continue
            if not pickcode_of(node):
                continue
            parsed = parse_episode(vname)
            if not parsed:
                continue
            p_season, p_ep = parsed
            r_season, r_ep = _resolve_episode(show.keyword, p_season, int(season), p_ep, caps)
            # 若所在目录本身就是目标 Season 目录，且文件没写季号/被归为第 1 季但集号在目标季范围内，归入目标季
            if r_season != int(season):
                if p_season == 1 and p_ep in missing_set and int(season) >= 2:
                    r_season, r_ep = int(season), p_ep
                else:
                    continue
            if r_ep not in missing_set:
                continue
            # 优先选顶层文件（depth 越小越好），同深度选体积更大的（高画质/BDRip）
            prio = (-depth, size)
            prev = best_by_ep.get(r_ep)
            if prev is None or prio > prev[0]:
                comp_sub = _pick_companion_subtitle(vname, children)
                best_by_ep[r_ep] = (prio, folder_name, node, comp_sub)

    for folder_name in cand_folders:
        if deadline is not None and time.monotonic() >= deadline:
            break
        show_path = f"{library}/{folder_name}"
        try:
            sub_nodes = _list_dir(session, show_path, deadline)
        except Exception:
            continue
        for sub in sub_nodes:
            if not getattr(sub, "is_dir", False):
                continue
            m = _SEASON_DIR_RE.match(str(getattr(sub, "name", "") or "").strip())
            if m and int(m.group(1)) == int(season):
                _walk(folder_name, getattr(sub, "path", f"{show_path}/{sub.name}"), 0)

    if not best_by_ep:
        return {"healed_episodes": [], "healed_strms": 0, "healed_subtitles": 0}

    healed_eps: list[int] = []
    healed_strms = 0
    healed_subs = 0
    strm_root = Path(job_cfg.strm_root)
    for ep in sorted(best_by_ep):
        _, folder_name, video_node, comp_sub = best_by_ep[ep]
        code = pickcode_of(video_node)
        vname = str(getattr(video_node, "name", "") or "")
        relative = strm_relative(folder_name, int(season), ep, vname)
        target_path = strm_root / relative
        # 严禁覆盖已有 .strm
        if target_path.exists():
            continue
        try:
            url = _play_url(job_cfg, code, vname)
        except Exception as exc:
            log.warning("云端自愈生成播放地址失败 [%s S%02dE%02d]: %s", show.keyword, season, ep, exc)
            continue
        if job_cfg.dry_run:
            healed_eps.append(ep)
            healed_strms += 1
            continue
        try:
            written = commit_strm(job_cfg.strm_root, relative, url, cancel=getattr(session, "cancel", None))
        except Exception as exc:
            log.warning("云端自愈写 .strm 失败 [%s S%02dE%02d]: %s", show.keyword, season, ep, exc)
            continue
        healed_eps.append(ep)
        healed_strms += 1
        # 同步伴随中文字幕（若本地尚无同名前缀外挂字幕）
        if comp_sub is not None and written:
            sub_code = pickcode_of(comp_sub)
            sub_name = str(getattr(comp_sub, "name", "") or "")
            sub_ext = Path(sub_name).suffix.lower() or ".ass"
            strm_p = Path(written)
            sub_out = strm_p.with_name(f"{strm_p.stem}.chi.default{sub_ext}")
            if sub_code and not sub_out.exists():
                try:
                    sub_url = _subtitle_url(job_cfg, sub_code, sub_name)
                    resp = httpx.get(sub_url, headers={"User-Agent": ""}, timeout=25, follow_redirects=True)
                    if resp.status_code == 200 and len(resp.content) > 200:
                        sub_out.write_bytes(resp.content)
                        healed_subs += 1
                except Exception as sub_exc:
                    log.debug("云端伴随字幕下载跳过 [%s S%02dE%02d]: %s", show.keyword, season, ep, sub_exc)

    if healed_strms:
        log.info(
            "云端到地自愈完成：%s S%02d 补生成 %d 个 .strm（%s）及 %d 个伴随字幕",
            show.keyword,
            season,
            healed_strms,
            ",".join(f"E{e:02d}" for e in healed_eps),
            healed_subs,
        )
    return {
        "healed_episodes": healed_eps,
        "healed_strms": healed_strms,
        "healed_subtitles": healed_subs,
    }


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
        if service.tmdb.api_key:
            try:
                tid = int(s.tmdb_id or 0) or service.tmdb.resolve_id_cached(s)
                if tid:
                    s.tmdb_id = tid
                    service.tmdb.season_aired_bounds(tid, int(s.season or 1), moment)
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

    # Round-Robin 轮转排序：从未补过 / 最久未补的番优先，同龄再按缺集最少优先，杜绝大缺口番被饿死
    prev_hist = service.store.get_kv("missing_hunt_history")
    if not isinstance(prev_hist, dict):
        prev_hist = {}

    def _target_sort_key(r: dict[str, Any]) -> tuple[float, int, str]:
        k = f"{r.get('show') or ''}|{int(r.get('season') or 1)}"
        rec = prev_hist.get(k)
        last_ts = float(rec.get("ts") or 0.0) if isinstance(rec, dict) else 0.0
        return (last_ts, len(r.get("missing_episodes") or []), str(r.get("show") or ""))

    targets.sort(key=_target_sort_key)
    targets = targets[: max(1, int(max_shows))]

    show_map = {(s.keyword, int(s.season or 1)): s for s in shows}
    seen = service.store.load_seen()
    job_cfg: JobConfig = service._build_job_config(season_caps=caps, max_submit=max_submit, shows=shows)
    job_cfg.search.bounds_of = service.tmdb.bounds_factory(moment)
    submit_cap = max(1, int(max_submit or service.cfg.max_submit_per_run))

    unlocked_total = 0
    healed_strms_total = 0
    healed_subs_total = 0
    candidate_picks: list[Pick] = []
    fallback_total = 0
    per_show_log: list[dict[str, Any]] = []
    dead_hashes = {
        str(ih).strip().lower()
        for ih, row in (seen.get("hashes") or {}).items()
        if isinstance(row, dict) and row.get("status") in {"failed", "no_pack", "empty_pack", "dead_seed", "missing_retry"}
    }

    inbox = _dated_inbox(job_cfg, moment)
    submitted: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []

    session = None if job_cfg.dry_run else service._session()
    owned: _OwnedIndex | None = None
    try:
        if session is not None:
            logged_in = _call(session, session.check_login)
            if not logged_in:
                return {"ok": False, "error": "115 未登录", "trigger": trigger, "submitted": [], "per_show": per_show_log}
            owned_deadline = time.monotonic() + _OWNED_CHECK_BUDGET
            owned = _OwnedIndex(session, job_cfg, deadline=owned_deadline)

        for idx_row, row in enumerate(targets, start=1):
            if service.cancel.is_set():
                break
            sname = str(row["show"])
            snum = int(row["season"])
            miss_eps = [int(e) for e in (row.get("missing_episodes") or [])]
            show_obj = show_map.get((sname, snum)) or Show(keyword=sname, season=snum)
            if hasattr(service, "_report"):
                service._report(
                    {
                        "job": "fill_missing",
                        "phase": "running",
                        "dry_run": bool(job_cfg.dry_run),
                        "index": idx_row,
                        "total": len(targets),
                        "current": f"{sname} S{snum:02d}",
                        "result": f"缺 {len(miss_eps)} 集",
                        "healed_strms": healed_strms_total,
                        "submitted": len(candidate_picks),
                    }
                )

            # 第 0 层：云端到地自愈（115 已有片源含嵌套子目录，直接零下载补生成标准 .strm + 伴随中文字幕）
            healed_strms = 0
            healed_subs = 0
            if session is not None and owned is not None and miss_eps:
                try:
                    heal_res = heal_missing_strms_from_cloud(
                        session,
                        job_cfg,
                        owned,
                        show_obj,
                        snum,
                        miss_eps,
                        deadline=owned._deadline,
                    )
                    healed_eps = set(heal_res.get("healed_episodes") or [])
                    healed_strms = int(heal_res.get("healed_strms") or 0)
                    healed_subs = int(heal_res.get("healed_subtitles") or 0)
                    healed_strms_total += healed_strms
                    healed_subs_total += healed_subs
                    if healed_eps:
                        miss_eps = [e for e in miss_eps if e not in healed_eps]
                except Exception as heal_exc:
                    log.warning("云端到地自愈异常 [%s S%02d]: %s", sname, snum, heal_exc)

            if not miss_eps:
                per_show_log.append(
                    {
                        "show": sname,
                        "season": snum,
                        "missing_count": 0,
                        "healed_strms": healed_strms,
                        "healed_subtitles": healed_subs,
                        "torrents_found": 0,
                        "picks_selected": 0,
                        "raw_fallback": 0,
                        "llm_rescued": 0,
                        "unlocked_moved": 0,
                    }
                )
                continue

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
                    "healed_strms": healed_strms,
                    "healed_subtitles": healed_subs,
                    "torrents_found": len(torrents),
                    "picks_selected": len(unblocked),
                    "raw_fallback": fb_cnt,
                    "llm_rescued": llm_rescued,
                    "unlocked_moved": unlocked,
                }
            )

        if job_cfg.dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "trigger": trigger,
                "scanned_shows": len(targets),
                "unlocked_false_moved": unlocked_total,
                "healed_strms": healed_strms_total,
                "healed_subtitles": healed_subs_total,
                "picks": [_pick_row(p) for p in candidate_picks[:submit_cap]],
                "submitted": [],
                "fallback_raw_picks": fallback_total,
                "per_show": per_show_log,
            }

        chosen: list[Pick] = []
        skip_owned_index = owned if job_cfg.skip_owned else None
        for pick in candidate_picks:
            if len(chosen) >= submit_cap:
                break
            if _episode_blocked(seen, pick, moment):
                continue
            if skip_owned_index is not None:
                try:
                    if skip_owned_index.has(pick) is True:
                        notes.append({"show": pick.show, "title": pick.torrent.title, "reason": "115库里已有这一集"})
                        continue
                except Exception:
                    pass
            chosen.append(pick)

        if chosen and session is not None:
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
        if session is not None:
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
    if healed_strms_total > 0 and getattr(service, "emby", None) and service.emby.configured:
        try:
            service.emby.refresh_library(service.cfg.emby_library)
        except Exception:
            pass

    # 持久化每部剧的最近补缺诊断摘要，供驾驶舱区分「待轮到」与「无源/受阻需关注」
    try:
        hist = service.store.get_kv("missing_hunt_history")
        if not isinstance(hist, dict):
            hist = {}
        sub_by_key: dict[tuple[str, int], int] = {}
        for row in submitted:
            k = (str(row.get("show") or ""), int(row.get("season") or 1))
            sub_by_key[k] = sub_by_key.get(k, 0) + 1
        reasons_by_show: dict[str, list[str]] = {}
        for n in notes:
            sh = str(n.get("show") or "")
            rs = str(n.get("reason") or "").strip()
            if sh and rs:
                bucket = reasons_by_show.setdefault(sh, [])
                if rs not in bucket:
                    bucket.append(rs)
        stamp = moment.strftime("%m-%d %H:%M")
        now_ts = time.time()
        for entry in per_show_log:
            sh = str(entry.get("show") or "")
            sn = int(entry.get("season") or 1)
            if not sh:
                continue
            hist[f"{sh}|{sn}"] = {
                "at": stamp,
                "ts": now_ts,
                "torrents_found": int(entry.get("torrents_found") or 0),
                "picks_selected": int(entry.get("picks_selected") or 0),
                "submitted": int(sub_by_key.get((sh, sn), 0)),
                "healed_strms": int(entry.get("healed_strms") or 0),
                "reasons": reasons_by_show.get(sh, [])[:2],
            }
        service.store.set_kv("missing_hunt_history", hist)
    except Exception:
        pass

    service._funnel_cache = (0.0, [])
    return {
        "ok": True,
        "dry_run": False,
        "trigger": trigger,
        "inbox": inbox,
        "scanned_shows": len(targets),
        "unlocked_false_moved": unlocked_total,
        "healed_strms": healed_strms_total,
        "healed_subtitles": healed_subs_total,
        "submitted": submitted,
        "fallback_raw_picks": fallback_total,
        "notes": notes,
        "per_show": per_show_log,
    }
