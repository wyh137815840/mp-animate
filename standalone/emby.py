"""独立直连 Emby API：按库名精确刷新媒体库 + 异步预热新生成的 .strm。"""

from __future__ import annotations

import logging
import threading
from typing import Iterable

import httpx

log = logging.getLogger("anime115.emby")


def format_chapter_time(seconds: float) -> str:
    """将秒数格式化为 Emby Chapter API 所需的 HH:MM:SS.mmm 字符串。"""
    ms_total = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


class EmbyClient:
    """不依赖 MoviePilot ModuleManager，直接调用 Emby REST API。"""

    def __init__(self, host: str, api_key: str):
        self.host = (host or "").rstrip("/")
        self.api_key = (api_key or "").strip()
        self._chapter_api_checked_at: float = 0.0
        self._chapter_api_ok: bool = False

    @property
    def configured(self) -> bool:
        return bool(self.host and self.api_key)

    def _find_library_id(self, client: httpx.Client, library_name: str) -> tuple[str, str] | None:
        wanted = (library_name or "").strip().casefold()
        if not wanted:
            return None
        resp = client.get(f"{self.host}/Library/VirtualFolders", params={"api_key": self.api_key})
        resp.raise_for_status()
        for item in resp.json() or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("Name") or "")
            item_id = str(item.get("ItemId") or item.get("Id") or "")
            if item_id and name.casefold() == wanted:
                return item_id, name
        return None

    def refresh_library(self, library_name: str) -> str:
        """只刷新指定名字的媒体库，找不到绝不回退刷全库。"""
        if not self.configured:
            return "未配置 Emby 连接"
        try:
            with httpx.Client(timeout=20) as client:
                found = self._find_library_id(client, library_name)
                if not found:
                    return f"没有找到名为 {library_name} 的 Emby 媒体库"
                lib_id, real_name = found
                resp = client.post(
                    f"{self.host}/Items/{lib_id}/Refresh",
                    params={
                        "Recursive": "true",
                        "ImageRefreshMode": "Default",
                        "MetadataRefreshMode": "Default",
                        "ReplaceAllImages": "false",
                        "ReplaceAllMetadata": "false",
                        "api_key": self.api_key,
                    },
                )
                if resp.status_code in {200, 204}:
                    return f"已通知 Emby 刷新媒体库 {real_name}"
                return f"Emby 刷新返回 HTTP {resp.status_code}"
        except Exception as exc:
            return f"刷新 Emby 失败：{exc}"

    def probe_once(self, library_name: str, paths: Iterable[str]) -> int:
        wanted = {str(p) for p in (paths or []) if p}
        if not wanted or not self.configured:
            return 0
        with httpx.Client(timeout=90) as client:
            found = self._find_library_id(client, library_name)
            if not found:
                return 0
            lib_id, _ = found
            resp = client.get(
                f"{self.host}/Items",
                params={
                    "ParentId": lib_id,
                    "Recursive": "true",
                    "IncludeItemTypes": "Episode",
                    "Fields": "Path",
                    "Limit": 20000,
                    "api_key": self.api_key,
                },
            )
            if resp.status_code != 200:
                return 0
            items = (resp.json() or {}).get("Items") or []
            by_path = {
                str(it.get("Path") or ""): str(it.get("Id") or "")
                for it in items
                if isinstance(it, dict) and it.get("Path") and it.get("Id")
            }
            done = 0
            for path in sorted(wanted):
                item_id = by_path.get(path)
                if not item_id:
                    continue
                try:
                    client.post(f"{self.host}/Items/{item_id}/PlaybackInfo", params={"api_key": self.api_key}, json={})
                    done += 1
                except Exception:
                    continue
            return done

    def start_prewarm(self, library_name: str, paths: list[str], cancel: threading.Event | None = None,
                      rounds: int = 5, wait: int = 45) -> None:
        targets = sorted({str(p) for p in (paths or []) if p})
        if not targets or not self.configured:
            return

        def worker():
            for idx in range(max(1, rounds)):
                if cancel is not None and cancel.is_set():
                    return
                try:
                    count = self.probe_once(library_name, targets)
                    if count:
                        log.info("已给 Emby 预热 %d/%d 集媒体信息", count, len(targets))
                    if count >= len(targets):
                        return
                except Exception as exc:
                    log.warning("预热 Emby 失败：%s", type(exc).__name__)
                if idx + 1 >= rounds:
                    return
                if cancel is not None and cancel.wait(max(5, wait)):
                    return

        threading.Thread(target=worker, name="anime115-prewarm", daemon=True).start()

    def list_library_episodes(
        self,
        library_name: str,
        fields: str = "Path,Chapters,ProviderIds,RunTimeTicks,SeriesName,ParentIndexNumber,IndexNumber",
    ) -> list[dict]:
        """列出指定 Emby 媒体库下的全部剧集条目。"""
        if not self.configured:
            return []
        try:
            with httpx.Client(timeout=45) as client:
                found = self._find_library_id(client, library_name)
                if not found:
                    return []
                lib_id, _ = found
                resp = client.get(
                    f"{self.host}/Items",
                    params={
                        "ParentId": lib_id,
                        "Recursive": "true",
                        "IncludeItemTypes": "Episode",
                        "Fields": fields,
                        "Limit": 30000,
                        "api_key": self.api_key,
                    },
                )
                if resp.status_code != 200:
                    return []
                items = (resp.json() or {}).get("Items") or []
                return [it for it in items if isinstance(it, dict)]
        except Exception as exc:
            log.debug("查询 Emby 媒体库剧集失败：%s", exc)
            return []

    def active_anime_sessions(self, strm_root: str = "") -> list[dict]:
        """查询当前 Emby 正在播放的番剧会话（零配置感知观影进度）。"""
        if not self.configured:
            return []
        root_norm = (strm_root or "").rstrip("/")
        try:
            with httpx.Client(timeout=10) as client:
                resp = client.get(f"{self.host}/Sessions", params={"api_key": self.api_key})
                if resp.status_code != 200:
                    return []
                rows = resp.json() or []
        except Exception:
            return []

        active: list[dict] = []
        for s in rows:
            if not isinstance(s, dict):
                continue
            item = s.get("NowPlayingItem")
            if not isinstance(item, dict) or item.get("Type") != "Episode":
                continue
            path = str(item.get("Path") or "")
            if root_norm and path and not path.startswith(root_norm):
                continue
            play_state = s.get("PlayState") or {}
            pos_ticks = int(play_state.get("PositionTicks") or 0)
            run_ticks = int(item.get("RunTimeTicks") or 0)
            pct = round((pos_ticks / run_ticks) * 100.0, 1) if run_ticks > 0 else 0.0
            active.append(
                {
                    "session_id": str(s.get("Id") or ""),
                    "user": str(s.get("UserName") or ""),
                    "client": str(s.get("Client") or ""),
                    "device": str(s.get("DeviceName") or ""),
                    "item_id": str(item.get("Id") or ""),
                    "series_name": str(item.get("SeriesName") or ""),
                    "season": int(item.get("ParentIndexNumber") or 0),
                    "episode": int(item.get("IndexNumber") or 0),
                    "name": str(item.get("Name") or ""),
                    "path": path,
                    "position_ticks": pos_ticks,
                    "runtime_ticks": run_ticks,
                    "progress_pct": min(100.0, max(0.0, pct)),
                    "is_paused": bool(play_state.get("IsPaused")),
                }
            )
        return active

    def probe_item_id(self, item_id: str | int) -> bool:
        """对指定 Emby ItemId 触发一次 PlaybackInfo 预探测。"""
        if not self.configured or not item_id:
            return False
        try:
            with httpx.Client(timeout=30) as client:
                r = client.post(f"{self.host}/Items/{item_id}/PlaybackInfo", params={"api_key": self.api_key}, json={})
                return r.status_code == 200
        except Exception:
            return False

    def has_chapter_api(self, force_check: bool = False) -> bool:
        """检查 Emby 是否已安装官方 Chapter API 插件（支持写入 IntroSkip 章节标记）。"""
        import time

        if not self.configured:
            return False
        now = time.monotonic()
        if not force_check and self._chapter_api_checked_at and (now - self._chapter_api_checked_at) < 300:
            return self._chapter_api_ok
        self._chapter_api_checked_at = now
        try:
            with httpx.Client(timeout=10) as client:
                r = client.get(f"{self.host}/Plugins", params={"api_key": self.api_key})
                if r.status_code == 200:
                    self._chapter_api_ok = any(
                        "chapter api" in str(p.get("Name") or "").lower()
                        for p in (r.json() or [])
                        if isinstance(p, dict)
                    )
        except Exception:
            self._chapter_api_ok = False
        return self._chapter_api_ok

    def get_item_chapters(self, item_id: str | int) -> list[dict]:
        if not self.configured or not item_id:
            return []
        try:
            with httpx.Client(timeout=15) as client:
                r = client.get(
                    f"{self.host}/chapter_api/get_chapters",
                    params={"id": int(item_id), "api_key": self.api_key},
                )
                if r.status_code == 200:
                    return [c for c in ((r.json() or {}).get("chapters") or []) if isinstance(c, dict)]
        except Exception:
            pass
        return []

    def set_intro_markers(
        self,
        item_id: str | int,
        op_range: tuple[float, float] | None,
        ed_range: tuple[float, float] | None = None,
        *,
        force: bool = False,
    ) -> dict:
        """通过 Emby Chapter API 写入片头/片尾跳过标记（IntroStart / IntroEnd / CreditsStart）。"""
        if not self.configured or not item_id:
            return {"action": "skip", "reason": "Emby 未配置"}
        if not op_range and not ed_range:
            return {"action": "skip", "reason": "无有效片头片尾时间点"}
        if not self.has_chapter_api():
            return {"action": "error", "reason": "Emby 未安装 Chapter API 插件"}

        existing = self.get_item_chapters(item_id)
        marker_indexes = [
            int(c["Index"])
            for c in existing
            if c.get("MarkerType") in {"IntroStart", "IntroEnd", "CreditsStart"} and "Index" in c
        ]
        if marker_indexes and not force:
            return {"action": "skip", "reason": "已有跳过标记"}

        with httpx.Client(timeout=20) as client:
            if marker_indexes and force:
                idx_csv = ",".join(str(i) for i in sorted(marker_indexes))
                client.get(
                    f"{self.host}/chapter_api/update_chapters",
                    params={"id": int(item_id), "action": "remove", "index_list": idx_csv, "api_key": self.api_key},
                )

            added = []
            if op_range:
                op_s, op_e = op_range
                for m_type, m_name, sec in (
                    ("intro_start", "片头 (OP)", op_s),
                    ("intro_end", "正片", op_e),
                ):
                    r = client.get(
                        f"{self.host}/chapter_api/update_chapters",
                        params={
                            "id": int(item_id),
                            "action": "add",
                            "name": m_name,
                            "type": m_type,
                            "time": format_chapter_time(sec),
                            "api_key": self.api_key,
                        },
                    )
                    if r.status_code == 200:
                        added.append((m_type, round(sec, 2)))
            if ed_range:
                ed_s, _ = ed_range
                r = client.get(
                    f"{self.host}/chapter_api/update_chapters",
                    params={
                        "id": int(item_id),
                        "action": "add",
                        "name": "片尾 (ED)",
                        "type": "credits_start",
                        "time": format_chapter_time(ed_s),
                        "api_key": self.api_key,
                    },
                )
                if r.status_code == 200:
                    added.append(("credits_start", round(ed_s, 2)))

        if not added:
            return {"action": "error", "reason": "Chapter API 写入未成功"}
        return {"action": "written", "item_id": str(item_id), "markers": added}
