"""独立 SQLite 存储层 + MoviePilot user.db 无损历史数据迁移。"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class StateStore:
    """WAL 模式轻量 SQLite 状态库，替代原 plugindata 巨型 JSON 单键读写。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextlib.contextmanager
    def _session(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    infohash TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE TABLE IF NOT EXISTS seen_hashes (
                    infohash TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS seen_episodes (
                    ep_key TEXT PRIMARY KEY,
                    infohash TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    finished_at TEXT NOT NULL,
                    summary TEXT NOT NULL
                );
                """
            )

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock, self._session() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row[0])
            except Exception:
                return default

    def set_kv(self, key: str, value: Any) -> None:
        text = json.dumps(value, ensure_ascii=False)
        now = time.time()
        with self._lock, self._session() as conn:
            conn.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, text, now),
            )

    def load_tasks(self, active_only: bool = False) -> list[dict]:
        with self._lock, self._session() as conn:
            if active_only:
                rows = conn.execute(
                    "SELECT payload FROM tasks WHERE status NOT IN ('moved', 'no_video', 'no_pack', 'empty_pack', 'dead_seed', 'archived') "
                    "OR payload LIKE '%\"strm_status\": \"failed\"%'"
                ).fetchall()
            else:
                rows = conn.execute("SELECT payload FROM tasks").fetchall()
        out = []
        for (raw,) in rows:
            try:
                item = json.loads(raw)
                if isinstance(item, dict):
                    out.append(item)
            except Exception:
                continue
        return out

    def save_tasks(self, tasks: list[dict]) -> None:
        now = time.time()
        rows = []
        for task in tasks or []:
            if not isinstance(task, dict):
                continue
            infohash = str(task.get("infohash") or "").strip().lower()
            if not infohash:
                continue
            status = str(task.get("status") or "submitted")
            rows.append((infohash, status, json.dumps(task, ensure_ascii=False), now))
        if not rows:
            return
        with self._lock, self._session() as conn:
            conn.executemany(
                "INSERT INTO tasks(infohash, status, payload, updated_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(infohash) DO UPDATE SET status=excluded.status, payload=excluded.payload, updated_at=excluded.updated_at",
                rows,
            )

    def pending_task_count(self) -> int:
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('moved', 'no_video', 'no_pack', 'empty_pack', 'dead_seed', 'archived') "
                "OR payload LIKE '%\"strm_status\": \"failed\"%'"
            ).fetchone()
            return int(row[0] if row else 0)

    def due_pending_task_count(self, now: float | None = None) -> int:
        """统计当前已到期（不在退避冷却中）的待整理任务数。"""
        ts = time.time() if now is None else float(now)
        tasks = self.load_tasks(active_only=True)
        due = 0
        for t in tasks:
            if t.get("strm_status") == "failed":
                due += 1
                continue
            if float(t.get("next_organize_at") or 0) <= ts:
                due += 1
        return due

    def backup_db(self, backup_dir: str | Path | None = None, keep: int = 7) -> dict:
        """使用 SQLite 在线 backup API 生成 WAL 安全快照，并按 keep 数量滚动清理旧备份。"""
        from datetime import datetime

        bdir = Path(backup_dir) if backup_dir else self.db_path.parent / "backup"
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d")
        target = bdir / f"{self.db_path.stem}-{stamp}.db"
        tmp = bdir / f"{target.name}.tmp"
        with self._lock:
            src = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
            dst = sqlite3.connect(str(tmp), timeout=30, check_same_thread=False)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            tmp.replace(target)
        # 滚动清理超出 keep 数量的旧快照
        existing = sorted(bdir.glob(f"{self.db_path.stem}-*.db"), key=lambda p: p.name, reverse=True)
        pruned = 0
        for old in existing[max(1, int(keep)):]:
            try:
                old.unlink()
                pruned += 1
            except OSError:
                pass
        return {
            "ok": True,
            "path": str(target),
            "bytes": target.stat().st_size,
            "kept": min(len(existing), max(1, int(keep))),
            "pruned": pruned,
        }

    def task_counts(self) -> dict[str, int]:
        with self._lock, self._session() as conn:
            rows = conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status").fetchall()
        return {str(st): int(cnt) for st, cnt in rows}

    def load_seen(self) -> dict:
        with self._lock, self._session() as conn:
            hash_rows = conn.execute("SELECT infohash, payload FROM seen_hashes").fetchall()
            ep_rows = conn.execute("SELECT ep_key, infohash FROM seen_episodes").fetchall()
        hashes = {}
        for ih, raw in hash_rows:
            try:
                hashes[str(ih)] = json.loads(raw)
            except Exception:
                continue
        episodes = {str(k): str(v) for k, v in ep_rows}
        return {"hashes": hashes, "episodes": episodes}

    def save_seen(self, seen: dict) -> None:
        if not isinstance(seen, dict):
            return
        now = time.time()
        hashes = seen.get("hashes") or {}
        episodes = seen.get("episodes") or {}
        h_rows = []
        for ih, info in hashes.items():
            key = str(ih or "").strip().lower()
            if not key or not isinstance(info, dict):
                continue
            h_rows.append((key, str(info.get("status") or "submitted"), json.dumps(info, ensure_ascii=False), now))
        e_rows = [(str(k), str(v).strip().lower(), now) for k, v in episodes.items() if k and v]
        with self._lock, self._session() as conn:
            if h_rows:
                conn.executemany(
                    "INSERT INTO seen_hashes(infohash, status, payload, updated_at) VALUES(?, ?, ?, ?) "
                    "ON CONFLICT(infohash) DO UPDATE SET status=excluded.status, payload=excluded.payload, updated_at=excluded.updated_at",
                    h_rows,
                )
            if e_rows:
                conn.executemany(
                    "INSERT INTO seen_episodes(ep_key, infohash, updated_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(ep_key) DO UPDATE SET infohash=excluded.infohash, updated_at=excluded.updated_at",
                    e_rows,
                )

    def record_run(self, payload: dict, max_keep: int = 100) -> dict:
        """保存精简运行记录（裁剪上万条被跳过的 notes，避免单条数 MB 阻塞接口）。"""
        compact = dict(payload or {})
        if isinstance(compact.get("notes"), list) and len(compact["notes"]) > 50:
            compact["notes_total"] = len(compact["notes"])
            compact["notes"] = compact["notes"][:50]
        if isinstance(compact.get("moves"), list) and len(compact["moves"]) > 100:
            compact["moves_total"] = len(compact["moves"])
            compact["moves"] = compact["moves"][:100]
        job = str(compact.get("job") or "unknown")
        ok = 1 if compact.get("ok") else 0
        finished_at = str(compact.get("finished_at") or "")
        summary_entry = {
            "job": job,
            "finished_at": finished_at,
            "ok": bool(ok),
            "dry_run": bool(compact.get("dry_run")),
            "error": compact.get("error") or "",
            "submitted": len(compact.get("submitted") or []),
            "picks": len(compact.get("picks") or []),
            "moved": compact.get("moved", 0),
            "organized": sum(
                1 for m in (payload.get("moves") or [])
                if isinstance(m, dict) and m.get("action") in {"move", "strm"} and not m.get("error")
            ),
            "emby": compact.get("emby") or "",
            "trigger": compact.get("trigger") or "",
        }
        with self._lock, self._session() as conn:
            conn.execute(
                "INSERT INTO runs(job, ok, finished_at, summary) VALUES(?, ?, ?, ?)",
                (job, ok, finished_at, json.dumps(summary_entry, ensure_ascii=False)),
            )
            conn.execute(
                "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)",
                (max_keep,),
            )
        self.set_kv("last_run", compact)
        return summary_entry

    def recent_runs(self, limit: int = 20) -> list[dict]:
        with self._lock, self._session() as conn:
            rows = conn.execute("SELECT summary FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for (raw,) in rows:
            try:
                out.append(json.loads(raw))
            except Exception:
                continue
        return out

    def migrate_from_mp_db(self, mp_db_path: str | Path) -> dict:
        """从 MoviePilot user.db 只读无损导入 tasks / seen / history / tmdb_aliases。"""
        src = Path(mp_db_path)
        if not src.is_file():
            return {"ok": False, "error": f"找不到 {src}"}
        uri = f"file:{src.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=15)
        try:
            rows = conn.execute(
                "SELECT key, value FROM plugindata WHERE plugin_id = 'Anime115'"
            ).fetchall()
            cfg_row = conn.execute(
                "SELECT value FROM systemconfig WHERE key = 'plugin.Anime115'"
            ).fetchone()
        finally:
            conn.close()

        data = {}
        for k, v in rows:
            try:
                data[k] = json.loads(v)
            except Exception:
                continue

        tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
        seen = data.get("seen") if isinstance(data.get("seen"), dict) else {}
        aliases = data.get("tmdb_aliases") if isinstance(data.get("tmdb_aliases"), dict) else None
        history = data.get("history") if isinstance(data.get("history"), list) else []

        if tasks:
            self.save_tasks(tasks)
        if seen:
            self.save_seen(seen)
        if aliases:
            self.set_kv("tmdb_aliases", aliases)
        if history and not self.recent_runs(1):
            with self._lock, self._session() as dst:
                for entry in reversed(history[:50]):
                    if isinstance(entry, dict):
                        dst.execute(
                            "INSERT INTO runs(job, ok, finished_at, summary) VALUES(?, ?, ?, ?)",
                            (
                                str(entry.get("job") or ""),
                                1 if entry.get("ok") else 0,
                                str(entry.get("finished_at") or ""),
                                json.dumps(entry, ensure_ascii=False),
                            ),
                        )

        plugin_cfg = {}
        if cfg_row and cfg_row[0]:
            try:
                plugin_cfg = json.loads(cfg_row[0])
            except Exception:
                plugin_cfg = {}

        self.set_kv("migrated_from_mp_at", time.time())
        return {
            "ok": True,
            "tasks_imported": len(tasks),
            "seen_hashes_imported": len((seen.get("hashes") or {})),
            "seen_episodes_imported": len((seen.get("episodes") or {})),
            "history_imported": len(history[:50]),
            "plugin_config_found": bool(plugin_cfg),
        }
