"""死种自愈与自动换源引擎：识别 115 长期 0% 停滞或报错死种 -> 清理 115 离线槽位 -> 拉黑死种 Hash -> 自动换源重抓。"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

from anime115.anime_jobs import (  # noqa: E402
    _ORGANIZE_FINISHED,
    _offline_index,
    _parse_time,
)

log = logging.getLogger("anime115.healer")

_FAIL_STATUSES = {"-1", "3", "4", "fail", "failed", "error", "失败"}


def _offline_done(item: dict[str, Any]) -> bool:
    if not isinstance(item, dict) or not item:
        return False
    st = str(item.get("status", item.get("status_text", ""))).strip().lower()
    if st in {"2", "done", "complete", "completed", "finish", "finished", "已完成"}:
        return True
    try:
        if float(item.get("percentDone") or 0) >= 100.0:
            return True
    except (TypeError, ValueError):
        pass
    fid = str(item.get("file_id") or item.get("fid") or "").strip()
    return bool(fid and fid != "0")


def _task_age_seconds(task: dict[str, Any], offline_item: dict[str, Any], now_ts: float) -> float:
    parsed = _parse_time(str(task.get("at") or ""))
    if parsed is not None:
        return max(0.0, now_ts - parsed.timestamp())
    try:
        add_time = int((offline_item or {}).get("add_time") or 0)
        if add_time > 1_000_000_000:
            return max(0.0, now_ts - float(add_time))
    except (TypeError, ValueError):
        pass
    return 0.0


def classify_dead_seed(
    task: dict[str, Any],
    offline_item: dict[str, Any] | None,
    now_ts: float | None = None,
    dead_seed_hours: float = 6.0,
    fail_grace_minutes: float = 15.0,
) -> tuple[bool, str]:
    """判定一条待整理任务在 115 上是否已沦为死种/报错废种。

    安全边界：
    - 已完成或已有 file_id 的任务绝不判定为死种；
    - 115 明确报错（status=-1/3/4）且超过短暂宽限期（默认 15 分钟）立即判死；
    - 下载进度 0% 且持续超过 dead_seed_hours（默认 6 小时）判为死种；
    - 半途卡死（0% < percentDone < 100%）且 last_update 冻结超过 2 * dead_seed_hours 判为死种。
    """
    if not isinstance(task, dict) or task.get("status") in _ORGANIZE_FINISHED:
        return False, ""
    if not isinstance(offline_item, dict) or not offline_item:
        return False, ""
    if _offline_done(offline_item):
        return False, ""

    ts = time.time() if now_ts is None else float(now_ts)
    age_s = _task_age_seconds(task, offline_item, ts)
    off_st = str(offline_item.get("status", offline_item.get("status_text", ""))).strip().lower()
    try:
        pct = float(offline_item.get("percentDone") or 0.0)
    except (TypeError, ValueError):
        pct = 0.0

    if off_st in _FAIL_STATUSES:
        if age_s >= max(0.0, fail_grace_minutes) * 60.0 or age_s == 0.0:
            return True, f"115离线失败(status={off_st})"
        return False, ""

    threshold_s = max(0.5, float(dead_seed_hours)) * 3600.0
    if pct <= 0.0 and age_s >= threshold_s:
        return True, f"0%死种停滞({age_s / 3600.0:.1f}h≥{dead_seed_hours:g}h)"

    if 0.0 < pct < 100.0:
        try:
            last_upd = int(offline_item.get("last_update") or 0)
        except (TypeError, ValueError):
            last_upd = 0
        freeze_limit = max(2.0, float(dead_seed_hours) * 2.0) * 3600.0
        if last_upd > 1_000_000_000 and (ts - last_upd) >= freeze_limit and age_s >= freeze_limit:
            return True, f"进度{pct:.0f}%冻结超{(ts - last_upd) / 3600.0:.1f}h"

    return False, ""


def heal_dead_seeds(
    tasks: list[dict[str, Any]],
    seen: dict[str, Any],
    session,
    *,
    dead_seed_hours: float = 6.0,
    target_hashes: set[str] | None = None,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """扫描或指定清理死种，拉黑旧 InfoHash 并收集需立刻换源重抓的 (剧名, 季)。"""
    ts = time.time() if now_ts is None else float(now_ts)
    now_iso = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()
    wanted = {str(h).strip().lower() for h in (target_hashes or set()) if str(h).strip()}

    listed: dict[str, dict] = {}
    offline_error = ""
    try:
        listed, _ = _offline_index(session)
    except Exception as exc:
        offline_error = str(exc)
        if not wanted:
            return {
                "ok": False,
                "dry_run": dry_run,
                "error": f"读取 115 离线列表失败：{exc}",
                "healed": [],
                "deleted_from_115": 0,
                "affected_shows": [],
            }

    hashes_map = seen.setdefault("hashes", {})
    episodes_map = seen.setdefault("episodes", {})
    healed: list[dict[str, Any]] = []
    affected: list[tuple[str, int]] = []
    deleted_115 = 0
    changed = False

    for task in tasks:
        if not isinstance(task, dict):
            continue
        ih = str(task.get("infohash") or "").strip().lower()
        if not ih:
            continue
        if wanted:
            if ih not in wanted:
                continue
            off = listed.get(ih)
            if off and _offline_done(off):
                # 已下载完成的任务不允许误当死种删掉
                continue
            reason = "手动触发换源重抓"
        else:
            if task.get("status") in _ORGANIZE_FINISHED:
                continue
            off = listed.get(ih)
            is_dead, reason = classify_dead_seed(
                task,
                off,
                now_ts=ts,
                dead_seed_hours=dead_seed_hours,
            )
            if not is_dead:
                continue

        show_name = str(task.get("show") or "").strip()
        try:
            season = int(task.get("season") or 1)
        except (TypeError, ValueError):
            season = 1
        try:
            episode = int(task.get("episode") or 0)
        except (TypeError, ValueError):
            episode = 0

        removed_115 = False
        del_err = ""
        if not dry_run and (ih in listed or wanted):
            del_fn = getattr(session, "delete_offline", None)
            if callable(del_fn):
                try:
                    del_fn(ih, delete_files=False)
                    removed_115 = True
                    deleted_115 += 1
                except Exception as exc:
                    del_err = str(exc)
                    log.warning("清理 115 死种任务 %s 失败（仍拉黑换源）：%s", ih[:10], exc)

        if not dry_run:
            task["status"] = "dead_seed"
            task["organize_reason"] = reason
            task["healed_at"] = now_iso
            task.pop("next_organize_at", None)
            task.pop("organize_backoff_count", None)
            if task.get("strm_status") == "failed":
                task.pop("strm_status", None)

            prev_hash_row = hashes_map.get(ih)
            if not isinstance(prev_hash_row, dict):
                prev_hash_row = {
                    "at": task.get("at") or now_iso,
                    "show": show_name,
                    "season": season,
                    "episode": episode,
                    "folder": task.get("folder") or "",
                    "title": task.get("title") or "",
                }
                hashes_map[ih] = prev_hash_row
            prev_hash_row["status"] = "dead_seed"
            prev_hash_row["healed_at"] = now_iso
            prev_hash_row["reason"] = reason

            # 若 seen_episodes 中没有指向记录，补齐以便 _episode_blocked 识别 dead_seed 放行新 hash
            if show_name and season > 0 and episode > 0:
                ep_key = f"{show_name}|{season}|{episode}"
                if not episodes_map.get(ep_key):
                    episodes_map[ep_key] = ih
            changed = True

        pair = (show_name, max(1, season))
        if show_name and pair not in affected:
            affected.append(pair)

        healed.append(
            {
                "infohash": ih,
                "show": show_name,
                "season": season,
                "episode": episode,
                "title": task.get("title") or "",
                "reason": reason,
                "deleted_115": removed_115,
                "delete_error": del_err,
            }
        )

    return {
        "ok": True,
        "dry_run": dry_run,
        "changed": changed,
        "healed": healed,
        "healed_count": len(healed),
        "deleted_from_115": deleted_115,
        "affected_shows": [{"show": s, "season": sn} for s, sn in affected],
        "offline_warning": offline_error,
    }
