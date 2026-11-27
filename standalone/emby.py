"""独立直连 Emby API：按库名精确刷新媒体库 + 异步预热新生成的 .strm。"""

from __future__ import annotations

import logging
import threading
from typing import Iterable

import httpx

log = logging.getLogger("anime115.emby")


class EmbyClient:
    """不依赖 MoviePilot ModuleManager，直接调用 Emby REST API。"""

    def __init__(self, host: str, api_key: str):
        self.host = (host or "").rstrip("/")
        self.api_key = (api_key or "").strip()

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
