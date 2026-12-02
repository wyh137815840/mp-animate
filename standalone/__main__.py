"""命令行入口：支持常驻服务启动、从 MoviePilot 数据库迁移、以及单次作业运行。"""

from __future__ import annotations

import argparse
import json
import logging
import os

from .config import ServiceConfig
from .runner import AnimeService
from .store import StateStore


class _SkipHealthFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "GET /health " not in record.getMessage()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_SkipHealthFilter())
    parser = argparse.ArgumentParser(description="Anime115 独立轻量容器服务")
    sub = parser.add_subparsers(dest="cmd")

    serve_p = sub.add_parser("serve", help="启动常驻 HTTP + 订阅监控守护服务")
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8095")))
    serve_p.add_argument("--migrate-mp-db", default=os.environ.get("MIGRATE_MP_DB", ""), help="首次启动时自动迁移的 MP user.db 路径")

    mig_p = sub.add_parser("migrate", help="从 MoviePilot user.db 无损导入历史数据")
    mig_p.add_argument("--mp-db", required=True, help="MoviePilot user.db 路径")

    run_p = sub.add_parser("run", help="单次同步运行指定作业")
    run_p.add_argument(
        "job",
        choices=["daily", "organize", "flatten", "strm", "split", "subtitles", "intro_skip", "heal", "fill_missing", "airing", "backup", "sync_subs"],
    )
    run_p.add_argument("--root", default="")

    args = parser.parse_args(argv)
    cfg = ServiceConfig.load()

    if args.cmd == "migrate":
        store = StateStore(cfg.db_path)
        res = store.migrate_from_mp_db(args.mp_db)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "run":
        svc = AnimeService(cfg)
        try:
            dispatch = {
                "daily": svc.execute_daily,
                "organize": svc.execute_organize,
                "flatten": svc.execute_flatten,
                "strm": lambda: svc.execute_strm(args.root),
                "split": lambda: svc.execute_split(args.root),
                "subtitles": lambda: svc.execute_subtitles(args.root),
                "intro_skip": lambda: svc.execute_intro_skip(args.root),
                "heal": svc.execute_heal,
                "fill_missing": lambda: svc.execute_fill_missing(show_filter=args.root),
                "airing": svc.check_airing_once,
                "backup": svc.execute_backup,
                "sync_subs": svc.check_subscriptions_once,
            }
            res = dispatch[args.job]()
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        finally:
            svc.stop()

    # 默认 serve
    mp_db = getattr(args, "migrate_mp_db", "") or os.environ.get("MIGRATE_MP_DB", "")
    if mp_db:
        store = StateStore(cfg.db_path)
        if not store.get_kv("migrated_from_mp_at"):
            res = store.migrate_from_mp_db(mp_db)
            logging.getLogger("anime115").info("首次启动自动从 MP 迁移结果：%s", res)

    import uvicorn
    from .app import create_app

    host = getattr(args, "host", "0.0.0.0")
    port = getattr(args, "port", int(os.environ.get("PORT", "8095")))
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
