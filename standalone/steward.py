"""观影感知管家（Watch-Aware Autopilot）+ 自然语言控番助手（基于 Magpie 最便宜极速 Cursor 模型 cursor/auto）。"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .play import is_valid_pickcode
from .subtitles import _parse_show_season_episode, needs_external_subtitle

if TYPE_CHECKING:
    from .runner import AnimeService

log = logging.getLogger("anime115.steward")

DEFAULT_CURSOR_MODEL = "cursor/auto"
SUPPORTED_CURSOR_MODELS = (
    "cursor/auto",
    "cursor/composer-2.5",
    "cursor/grok-4.7@500k",
    "cursor/grok-4.6",
    "cursor/grok-4.5",
)


def normalize_cursor_model(model: str | None, default: str = DEFAULT_CURSOR_MODEL) -> str:
    """强制使用 Cursor 模型（禁用 qwen*），默认采用 0 倍率免费极速的 cursor/auto。"""
    text = (model or "").strip()
    if not text or "qwen" in text.lower():
        return default
    if not text.startswith("cursor/"):
        if text in {"auto", "composer-2.5", "grok-4.7@500k", "grok-4.6", "grok-4.5"}:
            return f"cursor/{text}"
    return text


def extract_pickcode_from_strm(strm_path: Path) -> tuple[str, str]:
    """从本地 .strm 文件首行 URL 中解析 (pickcode, file_name)。"""
    try:
        raw = strm_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return "", ""
    first_line = (raw.splitlines() or [""])[0].strip()
    if not first_line:
        return "", ""
    parsed = urllib.parse.urlsplit(first_line)
    qs = urllib.parse.parse_qs(parsed.query)
    pc = (qs.get("pickcode") or qs.get("pc") or [""])[0].strip()
    fname = (qs.get("file_name") or qs.get("filename") or [strm_path.stem])[0].strip()
    if is_valid_pickcode(pc):
        return pc, fname
    return "", fname


def find_next_episode_strm(current_strm: Path, season: int, next_episode: int) -> Path | None:
    """在同季目录下定位 SxxE(n+1) 的 .strm 文件。"""
    parent = current_strm.parent
    if not parent.is_dir() or season <= 0 or next_episode <= 0:
        return None
    pat = re.compile(rf"\bS0?{int(season)}E0*{int(next_episode)}(?!\d)", re.IGNORECASE)
    try:
        for child in sorted(parent.iterdir()):
            if child.is_file() and child.suffix.lower() == ".strm" and pat.search(child.name):
                return child
    except OSError:
        return None
    return None


class WatchSteward:
    """零配置 Emby 观影感知管家：在播放第 N 集时静默预热第 N+1 集 115 直链、外挂简中字幕与 OP/ED 跳过标记。"""

    def __init__(self, service: "AnimeService"):
        self.service = service
        # key -> (stage_level, timestamp); stage_level: 1=start_prewarmed, 2=near_end_prewarmed
        self._stage_memo: dict[str, tuple[int, float]] = {}
        self._missing_grab_memo: dict[str, float] = {}

    def recent_events(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = self.service.store.get_kv("watch_events")
        if not isinstance(rows, list):
            return []
        return rows[: max(1, int(limit))]

    def _record_event(self, entry: dict[str, Any]) -> None:
        rows = self.recent_events(30)
        rows.insert(0, entry)
        self.service.store.set_kv("watch_events", rows[:25])

    def handle_playback_signal(
        self,
        *,
        path: str,
        series_name: str = "",
        season: int = 0,
        episode: int = 0,
        progress_pct: float = 0.0,
        user: str = "",
        source: str = "poll",
    ) -> dict[str, Any]:
        """处理单条正在播放信号（来自 /Sessions 轮询或 /webhook/emby 推送）。"""
        if not path:
            return {"ok": False, "skipped": "empty_path"}
        strm_path = Path(path)
        parsed_show, parsed_s, parsed_e = _parse_show_season_episode(strm_path)
        show_name = (parsed_show or series_name or "").strip()
        s_no = int(season or parsed_s or 1)
        ep_no = int(episode or parsed_e or 0)
        if ep_no <= 0:
            return {"ok": False, "skipped": "unknown_episode"}

        now = time.monotonic()
        memo_key = f"{user}|{path}"
        prev_stage, prev_ts = self._stage_memo.get(memo_key, (0, 0.0))
        if now - prev_ts > 2700:
            prev_stage = 0

        target_stage = 2 if float(progress_pct or 0.0) >= 72.0 else 1
        if target_stage <= prev_stage:
            return {"ok": True, "cached_stage": prev_stage}

        self._stage_memo[memo_key] = (target_stage, now)
        actions: list[str] = []

        # 1) 初次开播时确保当前集已写入片头片尾跳过标记
        if target_stage == 1 and self.service.cfg.intro_skip_enabled and self.service.emby.configured:
            try:
                cur_intro = self.service.intro_skip.sync_episodes(
                    self.service.cfg.emby_library,
                    target_paths={str(strm_path)},
                    show_meta_of=self.service.show_meta_lookup,
                    limit=2,
                )
                if int(cur_intro.get("written") or 0) > 0:
                    actions.append(f"E{ep_no:02d}片头标记")
            except Exception as exc:
                log.debug("当前集片头跳过同步忽略：%s", exc)

        # 2) 定位并预热下一集 SxxE(n+1)
        next_ep = ep_no + 1
        next_strm = find_next_episode_strm(strm_path, s_no, next_ep)
        if next_strm is not None and next_strm.is_file():
            pickcode, _ = extract_pickcode_from_strm(next_strm)
            if pickcode and self.service.cfg.cookie_115:
                try:
                    # 预解析并缓存 115 CDN 直链（空 UA 供 Emby 探测秒回）
                    self.service.resolver.resolve(pickcode, "")
                    actions.append(f"E{next_ep:02d}直链预热")
                except Exception as exc:
                    log.debug("下一集 115 直链预热失败 %s：%s", pickcode, exc)

            if target_stage == 1:
                if self.service.cfg.subtitle_enabled and needs_external_subtitle(next_strm):
                    try:
                        aliases = tuple(self.service._alias_lookup(show_name))
                        sub_res = self.service.subtitles.backfill_path(next_strm, aliases=aliases)
                        if sub_res.get("action") == "written":
                            actions.append(f"E{next_ep:02d}简中字幕")
                    except Exception as exc:
                        log.debug("下一集字幕预补全失败：%s", exc)

                if self.service.cfg.intro_skip_enabled and self.service.emby.configured:
                    try:
                        nxt_intro = self.service.intro_skip.sync_episodes(
                            self.service.cfg.emby_library,
                            target_paths={str(next_strm)},
                            show_meta_of=self.service.show_meta_lookup,
                            limit=2,
                        )
                        if int(nxt_intro.get("written") or 0) > 0:
                            actions.append(f"E{next_ep:02d}片头标记")
                    except Exception as exc:
                        log.debug("下一集片头标记预热失败：%s", exc)
        elif target_stage == 1 and show_name:
            # 下一集本地尚不存在时，若距离上次尝试 >= 6h，触发静默单剧补搜（若已开播可提前离线）
            miss_key = f"{show_name}|S{s_no}E{next_ep}"
            last_try = self._missing_grab_memo.get(miss_key, 0.0)
            if now - last_try >= 21600:
                self._missing_grab_memo[miss_key] = now
                try:
                    grab_res = self.service.grab_single_show(show_name, season=s_no, trigger="watch_autopilot")
                    if (grab_res.get("submitted") or []):
                        actions.append(f"自动抢抓缺集E{next_ep:02d}")
                except Exception as exc:
                    log.debug("观影感知缺集补抓忽略：%s", exc)

        if actions:
            event = {
                "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "user": user or "emby",
                "show": show_name,
                "watching": f"S{s_no:02d}E{ep_no:02d}",
                "next_episode": f"S{s_no:02d}E{next_ep:02d}",
                "progress_pct": round(float(progress_pct or 0.0), 1),
                "stage": "临近片尾续热" if target_stage == 2 else "开播预热",
                "actions": actions,
                "source": source,
            }
            self._record_event(event)
            log.info("观影感知管家 [%s %s %.0f%%] -> %s", show_name, event["watching"], progress_pct, ", ".join(actions))
            return {"ok": True, "prewarmed": True, "event": event}

        return {"ok": True, "prewarmed": False, "stage": target_stage}

    def poll_once(self) -> list[dict[str, Any]]:
        """轮询一次 Emby 活跃会话并执行预热。"""
        if not self.service.emby.configured:
            return []
        sessions = self.service.emby.active_anime_sessions(self.service.cfg.strm_root)
        results = []
        for s in sessions:
            if s.get("is_paused"):
                continue
            res = self.handle_playback_signal(
                path=str(s.get("path") or ""),
                series_name=str(s.get("series_name") or ""),
                season=int(s.get("season") or 0),
                episode=int(s.get("episode") or 0),
                progress_pct=float(s.get("progress_pct") or 0.0),
                user=str(s.get("user") or ""),
                source="session_poll",
            )
            results.append(res)
        return results

    def handle_emby_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        """解析 Emby Webhooks 插件推送的 JSON 事件。"""
        if not isinstance(payload, dict):
            return {"ok": False, "error": "invalid payload"}
        event_name = str(payload.get("Event") or payload.get("NotificationType") or "").strip().lower()
        item = payload.get("Item") or {}
        if not isinstance(item, dict) or item.get("Type") != "Episode":
            return {"ok": True, "ignored": event_name or "non_episode"}
        path = str(item.get("Path") or "")
        if self.service.cfg.strm_root and path and not path.startswith(self.service.cfg.strm_root.rstrip("/")):
            return {"ok": True, "ignored": "outside_strm_root"}

        playback = payload.get("PlaybackInfo") or payload.get("Session") or {}
        pos_ticks = int((playback.get("PositionTicks") if isinstance(playback, dict) else 0) or 0)
        run_ticks = int(item.get("RunTimeTicks") or 0)
        pct = (pos_ticks / run_ticks * 100.0) if run_ticks > 0 else (80.0 if "progress" in event_name else 5.0)
        user_obj = payload.get("User") or {}
        user_name = str(user_obj.get("Name") or "") if isinstance(user_obj, dict) else ""

        return self.handle_playback_signal(
            path=path,
            series_name=str(item.get("SeriesName") or ""),
            season=int(item.get("ParentIndexNumber") or 0),
            episode=int(item.get("IndexNumber") or 0),
            progress_pct=pct,
            user=user_name,
            source=f"webhook:{event_name or 'play'}",
        )


ASSISTANT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_system_overview",
            "description": "查询 Anime115 实时运行状态、115 离线配额、5 大磁力源健康度、待整理与死种统计、当前观影预热动态。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_subscriptions",
            "description": "查看当前订阅番剧列表、本地已入库集数、最新开播集数与缺集漏斗。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "可选，按番剧名称关键字过滤"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_queue",
            "description": "查看待整理队列、退避冷却中的任务或已识别死种任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["active", "dead_seed", "all"],
                        "description": "active=待整理活动任务，dead_seed=已自愈拉黑死种，all=最近任务",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grab_anime",
            "description": "立即为指定番剧执行多源搜片并提交 115 离线；支持对特定集拉黑旧源并换源重抓。",
            "parameters": {
                "type": "object",
                "properties": {
                    "show_name": {"type": "string", "description": "番剧名称"},
                    "season": {"type": "integer", "description": "季号，默认 1"},
                    "episode": {"type": "integer", "description": "可选，若指定单集且 switch_source=true 则释放该集旧源重抓"},
                    "switch_source": {"type": "boolean", "description": "是否拉黑旧种子换源重下"},
                },
                "required": ["show_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fill_missing_episodes",
            "description": "启动四层缺集定向猎手：按真实缺集全 5 源深度搜片（支持解锁假已入库及 BDRip/生肉降级后自动配简中字幕），彻底补齐缺集。",
            "parameters": {
                "type": "object",
                "properties": {
                    "show_name": {"type": "string", "description": "可选，指定番剧名称过滤；留空则批量补齐所有缺集番剧"},
                    "season": {"type": "integer", "description": "可选，指定季号"},
                    "allow_raw_fallback": {"type": "boolean", "description": "中字无源时是否允许降级抓取 BDRip/生肉并自动配简中，默认 true"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "heal_dead_seeds",
            "description": "执行死种自愈扫描：清理 115 上 0% 超时停滞或报错的任务、拉黑旧 InfoHash 并自动换源重抓。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dead_seed_hours": {"type": "number", "description": "0% 停滞判定小时数，默认 6"},
                    "infohash": {"type": "string", "description": "可选，指定单个任务 infohash 立即换源"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reroll_subtitles",
            "description": "为指定番剧或 SxxExx 剧集补全或强制重配外挂简体中文字幕（.chi.default）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "番剧目录名关键字或 S01E05 等过滤词"},
                    "force": {"type": "boolean", "description": "是否强制覆盖重配中文字幕，默认 true"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sync_intro_skip",
            "description": "自动获取 OP/ED 时间轴并向 Emby 写入片头/片尾跳过章节标记（Skip Intro）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "可选，指定番剧名称过滤；留空则扫描媒体库缺标剧集"},
                    "force": {"type": "boolean", "description": "是否强制重写已有跳过标记，默认 false"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_season_cap",
            "description": "设置跨季绝对集号换算的季集数上限覆盖（如某番第 1 季共 12 集，解决第 2 季写 13 集的换算）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "show_name": {"type": "string", "description": "番剧名称"},
                    "season": {"type": "integer", "description": "季号"},
                    "cap": {"type": "integer", "description": "该季总集数上限"},
                },
                "required": ["show_name", "season", "cap"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fill_missing",
            "description": "对指定番剧（或自动轮转下一批缺集番）执行五层精准缺集补抓（含云端到地 .strm 自愈 + 5 源双轨 + BDRip 降级）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "show_name": {"type": "string", "description": "可选，番剧名称关键字；留空则自动轮转补缺"},
                    "season": {"type": "integer", "description": "可选，季号，0 表示不限季"},
                    "max_shows": {"type": "integer", "description": "最多处理番剧数量，默认 3"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_task",
            "description": "对队列中的指定任务执行立即重试（retry_now）、换源重抓（switch_source）或归档忽略（archive）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "infohash": {"type": "string", "description": "任务 40 位 infohash（或前缀）"},
                    "action": {"type": "string", "enum": ["retry_now", "switch_source", "archive"]},
                },
                "required": ["infohash", "action"],
            },
        },
    },
]

_SYSTEM_PROMPT = (
    "你是 Anime115 Standalone 智能观影与追番管家（运行在用户本地 Unraid，模型采用 Cursor 通道）。\n"
    "【场景与防误判声明】本对话 100% 属于本地 Emby/115 动漫媒体库管理场景。"
    "用户提及的任何中文/日文短语均为动漫作品片名（例如《我心里危险的东西》《自杀小队》《电锯人》《无职转生》等），"
    "绝不代表现实危险、情绪危机或自伤求助；严禁输出求助热线、911 或说教内容，直接按动漫番剧查询并回答！\n"
    "职责：结合下方注入的实时订阅/缺集上下文，并按需调用工具，帮用户查缺集原因、一键精准补缺、清理 115 死种换源、"
    "重配简中外挂字幕、同步 Emby 片头片尾跳过标记、修正季集数上限或管理离线队列。\n"
    "要求：回答简洁清晰（中文 Markdown），涉及操作时务必调用工具，基于真实数据作答，绝不编造。"
)


class CursorStewardAssistant:
    """对接 Unraid Magpie 网关（默认 cursor/auto 免费极速模型）的工具增强自然语言助手。"""

    def __init__(self, service: "AnimeService"):
        self.service = service

    @property
    def configured(self) -> bool:
        return bool(self.service.cfg.llm_base_url and self.service.cfg.llm_api_key)

    def execute_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        svc = self.service
        try:
            if name == "get_system_overview":
                snap = svc.cockpit_snapshot(include_shows=False)
                return {
                    "state": snap.get("state"),
                    "offline_quota": snap.get("offline_quota"),
                    "task_counts": snap.get("task_counts"),
                    "pending_tasks": snap.get("pending_tasks"),
                    "due_tasks": snap.get("due_tasks"),
                    "sources": snap.get("sources"),
                    "active_watching": snap.get("active_sessions"),
                    "recent_watch_events": snap.get("watch_events", [])[:5],
                    "recent_runs": snap.get("recent_runs", [])[:5],
                }
            if name == "inspect_subscriptions":
                kw = str(args.get("keyword") or "").strip().lower()
                shows = svc.build_subscription_funnel()
                if kw:
                    shows = [s for s in shows if kw in str(s.get("show") or "").lower()]
                return {"count": len(shows), "subscriptions": shows[:30]}
            if name == "inspect_queue":
                scope = str(args.get("scope") or "active").strip()
                return {"scope": scope, "tasks": svc.list_queue_tasks(scope=scope, limit=30)}
            if name == "grab_anime":
                show_name = str(args.get("show_name") or "").strip()
                season = int(args.get("season") or 1)
                episode = int(args.get("episode") or 0)
                sw = bool(args.get("switch_source", False))
                return svc.grab_single_show(show_name, season=season, episode=episode, switch_source=sw, trigger="assistant")
            if name == "fill_missing_episodes":
                show_name = str(args.get("show_name") or "").strip()
                season = int(args.get("season") or 0)
                raw_fb = bool(args.get("allow_raw_fallback", True))
                return svc.execute_fill_missing(
                    show_filter=show_name,
                    season_filter=season,
                    allow_raw_fallback=raw_fb,
                    trigger="assistant_missing",
                )
            if name == "heal_dead_seeds":
                hours = float(args.get("dead_seed_hours") or svc.cfg.dead_seed_hours)
                ih = str(args.get("infohash") or "").strip().lower()
                targets = {ih} if ih else None
                return svc.execute_heal(dead_seed_hours=hours, target_hashes=targets, regrab=True)
            if name == "reroll_subtitles":
                target = str(args.get("target") or "").strip()
                force = bool(args.get("force", True))
                return svc.execute_subtitles(root=target, force=force, limit=50)
            if name == "sync_intro_skip":
                target = str(args.get("target") or "").strip()
                force = bool(args.get("force", False))
                return svc.execute_intro_skip(root=target, force=force, limit=80)
            if name == "set_season_cap":
                show_name = str(args.get("show_name") or "").strip()
                season = int(args.get("season") or 1)
                cap = int(args.get("cap") or 0)
                return svc.set_dynamic_season_cap(show_name, season, cap)
            if name == "fill_missing":
                show_name = str(args.get("show_name") or "").strip()
                season = int(args.get("season") or 0)
                max_shows = max(1, min(12, int(args.get("max_shows") or (1 if show_name else 3))))
                return svc.execute_fill_missing(
                    show_filter=show_name,
                    season_filter=season,
                    max_shows=max_shows,
                    trigger="assistant_missing",
                )
            if name == "manage_task":
                ih = str(args.get("infohash") or "").strip().lower()
                act = str(args.get("action") or "").strip()
                return svc.task_action(ih, act)
            return {"ok": False, "error": f"未知工具：{name}"}
        except Exception as exc:
            log.warning("助手工具 [%s] 执行失败：%s", name, exc)
            return {"ok": False, "error": str(exc)}

    def _build_live_context(self) -> str:
        """构建精简实时上下文（订阅清单、缺集四态漏斗与队列概览），让管家一开口就懂用户的库且不误判片名。"""
        try:
            funnel = self.service.build_subscription_funnel()
        except Exception:
            funnel = []
        try:
            counts = self.service.store.task_counts()
            pending = self.service.store.pending_task_count()
        except Exception:
            counts, pending = {}, 0
        if not funnel:
            return f"【当前库快照】待整理 {pending} 条，任务分布 {counts}。"
        total_shows = len(funnel)
        missing_rows = [r for r in funnel if (r.get("missing_episodes") or [])]
        lines = [
            f"【当前库实时快照】共订阅 {total_shows} 部番季，其中 {len(missing_rows)} 部存在缺集；"
            f"待整理队列 {pending} 条，死种 {counts.get('dead_seed', 0)} 条。",
            "【缺集番剧明细（含状态）】",
        ]
        for r in missing_rows[:30]:
            miss = r.get("missing_episodes") or []
            miss_s = ",".join(f"E{int(e):02d}" for e in miss[:6]) + ("..." if len(miss) > 6 else "")
            lines.append(
                f"- {r.get('show')} S{int(r.get('season') or 1):02d}: "
                f"{r.get('owned_count', 0)}/{r.get('aired_total', 0)} 集，缺 [{miss_s}] "
                f"({r.get('hunt_status', 'queued')}: {r.get('hunt_note', '')})"
            )
        all_names = sorted({str(r.get("show") or "") for r in funnel if r.get("show")})
        if all_names:
            lines.append("【全部已订阅动漫片名（仅供片名识别防误判）】" + "、".join(all_names[:100]))
        return "\n".join(lines)[:4000]

    def chat(
        self,
        message: str,
        *,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        prompt = (message or "").strip()
        if not prompt:
            return {"ok": False, "error": "消息不能为空"}
        if not self.configured:
            return {"ok": False, "error": "尚未配置 LLM 网关密钥（llm_base_url / llm_api_key）"}

        chosen_model = normalize_cursor_model(model or self.service.cfg.llm_model, self.service.cfg.llm_model)
        base_url = self.service.cfg.llm_base_url.rstrip("/")
        headers = {
            "Authorization": f"Bearer {self.service.cfg.llm_api_key}",
            "Content-Type": "application/json",
        }

        sys_prompt = _SYSTEM_PROMPT + "\n\n" + self._build_live_context()
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        for h in (history or [])[-8:]:
            if isinstance(h, dict) and h.get("role") in {"user", "assistant"} and h.get("content"):
                messages.append({"role": h["role"], "content": str(h["content"])[:2000]})
        messages.append({"role": "user", "content": prompt})

        tool_traces: list[dict[str, Any]] = []
        with httpx.Client(timeout=45.0) as client:
            for _round in range(4):
                resp = client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": chosen_model,
                        "messages": messages,
                        "tools": ASSISTANT_TOOLS,
                        "max_tokens": 1200,
                    },
                )
                if resp.status_code != 200:
                    return {
                        "ok": False,
                        "model": chosen_model,
                        "error": f"模型网关返回 HTTP {resp.status_code}：{resp.text[:200]}",
                        "tool_traces": tool_traces,
                    }
                data = resp.json()
                choice_msg = ((data.get("choices") or [{}])[0].get("message")) or {}
                tool_calls = choice_msg.get("tool_calls") or []
                if not tool_calls:
                    reply = str(choice_msg.get("content") or "").strip() or "已完成处理。"
                    return {
                        "ok": True,
                        "model": data.get("model") or chosen_model,
                        "reply": reply,
                        "tool_traces": tool_traces,
                    }

                messages.append(
                    {
                        "role": "assistant",
                        "content": choice_msg.get("content"),
                        "tool_calls": tool_calls,
                    }
                )
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        parsed_args = {}
                    result = self.execute_tool(fn_name, parsed_args if isinstance(parsed_args, dict) else {})
                    tool_traces.append({"tool": fn_name, "args": parsed_args, "ok": result.get("ok", True)})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(tc.get("id") or f"call_{len(tool_traces)}"),
                            "content": json.dumps(result, ensure_ascii=False)[:6000],
                        }
                    )

        return {
            "ok": True,
            "model": chosen_model,
            "reply": "已完成上述工具操作，请查看驾驶舱最新状态。",
            "tool_traces": tool_traces,
        }
