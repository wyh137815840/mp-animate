"""FastAPI 轻量 HTTP 服务：健康检查、手动触发、MP Webhook 秒级接收、AV 同款 115 302 跳转。"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import __version__
from .config import ServiceConfig
from .play import _is_lan_ip, is_valid_pickcode, parse_networks, redirect_location, sign_user_agent, verify_api_token
from .runner import AnimeService
from .ui import render_cockpit_html

log = logging.getLogger("anime115.app")


def create_app(config: ServiceConfig | None = None, start_loops: bool = True) -> FastAPI:
    cfg = config or ServiceConfig.load()
    service = AnimeService(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_loops:
            service.start_background_loops()
        yield
        service.stop()

    app = FastAPI(title="Anime115 Standalone", version=__version__, lifespan=lifespan)
    app.state.service = service

    def _check_auth(request: Request) -> JSONResponse | None:
        if not verify_api_token(cfg.api_token, dict(request.headers), request.query_params.get("token") or ""):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        return None

    @app.get("/", include_in_schema=False)
    def cockpit_page():
        return Response(content=render_cockpit_html(), media_type="text/html; charset=utf-8")

    @app.get("/health")
    def health():
        return {
            "ok": True,
            "version": __version__,
            "pending_tasks": service.store.pending_task_count(),
            "due_tasks": service.store.due_pending_task_count(),
            "known_subscriptions": len(service._known_sub_keys) if service._known_sub_keys is not None else 0,
            "sources": service.sources.breaker.snapshot(),
        }

    @app.get("/status")
    def status(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        return service.status_snapshot()

    @app.get("/api/cockpit")
    def api_cockpit(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        return service.cockpit_snapshot(include_shows=True)

    @app.post("/api/show/grab")
    async def api_show_grab(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        body = await request.json()
        show = str((body or {}).get("show") or "").strip()
        season = int((body or {}).get("season") or 1)
        episode = int((body or {}).get("episode") or 0)
        sw = bool((body or {}).get("switch_source", False))
        return await asyncio.to_thread(
            service.grab_single_show, show, season=season, episode=episode, switch_source=sw, trigger="cockpit"
        )

    @app.post("/api/show/subtitles")
    async def api_show_subtitles(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        body = await request.json()
        target = str((body or {}).get("target") or "").strip()
        force = bool((body or {}).get("force", True))
        limit = int((body or {}).get("limit") or 80)
        return await asyncio.to_thread(service.execute_subtitles, root=target, force=force, limit=limit)

    @app.post("/api/show/intro_skip")
    async def api_show_intro_skip(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        body = await request.json()
        target = str((body or {}).get("target") or "").strip()
        force = bool((body or {}).get("force", False))
        limit = int((body or {}).get("limit") or 150)
        return await asyncio.to_thread(service.execute_intro_skip, root=target, force=force, limit=limit)

    @app.post("/api/missing/fill")
    async def api_missing_fill(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        body = await request.json()
        show = str((body or {}).get("show") or "").strip()
        season = int((body or {}).get("season") or 0)
        raw_fb = bool((body or {}).get("allow_raw_fallback", True))
        max_shows = int((body or {}).get("max_shows") or 12)
        return await asyncio.to_thread(
            service.execute_fill_missing,
            show_filter=show,
            season_filter=season,
            allow_raw_fallback=raw_fb,
            max_shows=max_shows,
            trigger="cockpit_missing",
        )

    @app.post("/api/tasks/{infohash}/action")
    async def api_task_action(infohash: str, request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        body = await request.json()
        action = str((body or {}).get("action") or "").strip()
        return await asyncio.to_thread(service.task_action, infohash, action)

    @app.post("/api/assistant")
    async def api_assistant(request: Request):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        body = await request.json()
        msg = str((body or {}).get("message") or "").strip()
        history = (body or {}).get("history")
        model = (body or {}).get("model")
        return await asyncio.to_thread(
            service.assistant.chat, msg, history=history if isinstance(history, list) else None, model=model
        )

    @app.post("/webhook/emby")
    async def emby_webhook(request: Request):
        """接收 Emby 播放事件 Webhook，零延迟预热下一集 115 直链、字幕与片头跳过标记。"""
        peer = request.client.host if request.client is not None else ""
        is_lan = _is_lan_ip(peer, parse_networks(cfg.lan_networks))
        if not is_lan:
            denied = _check_auth(request)
            if denied is not None:
                return denied
        try:
            raw_ct = (request.headers.get("content-type") or "").lower()
            if "multipart" in raw_ct or "form" in raw_ct:
                form = await request.form()
                raw_data = form.get("data") or "{}"
                import json

                payload = json.loads(str(raw_data))
            else:
                payload = await request.json()
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"bad webhook payload: {exc}"}, status_code=400)
        return await asyncio.to_thread(
            service.watch_steward.handle_emby_webhook, payload if isinstance(payload, dict) else {}
        )

    @app.post("/webhook/mp")
    async def mp_webhook(request: Request):
        """接收 MoviePilot 事件推送，0ms 触发新订阅增量搜片。"""
        denied = _check_auth(request)
        if denied is not None:
            return denied
        service.trigger_webhook()
        return {"ok": True, "message": "triggered"}

    @app.post("/run")
    def run_job(request: Request, job: str = "daily", root: str = "", sync: bool = False, force: bool = False, limit: int = 200):
        denied = _check_auth(request)
        if denied is not None:
            return denied
        mapping = {
            "daily": lambda: service.execute_daily(trigger="api"),
            "organize": service.execute_organize,
            "flatten": service.execute_flatten,
            "strm": lambda: service.execute_strm(root),
            "split": lambda: service.execute_split(root),
            "subtitles": lambda: service.execute_subtitles(root, force=force, limit=limit),
            "intro_skip": lambda: service.execute_intro_skip(root, force=force, limit=limit),
            "heal": lambda: service.execute_heal(trigger="api"),
            "fill_missing": lambda: service.execute_fill_missing(show_filter=root, trigger="api_fill_missing"),
            "airing": service.check_airing_once,
            "backup": service.execute_backup,
            "sync_subs": service.check_subscriptions_once,
        }
        target = mapping.get(job)
        if target is None:
            return JSONResponse({"ok": False, "error": f"未知任务：{job}"}, status_code=400)
        if sync:
            return target()
        threading.Thread(target=target, name=f"anime115-api-{job}", daemon=True).start()
        return {"ok": True, "message": "已开始", "job": job}

    @app.api_route("/redirect", methods=["GET", "HEAD"], include_in_schema=False)
    def redirect_play(request: Request):
        """与 Av115Scraper/redirect 完全一致的 115 直链按客户端原样 UA 签名跳转。"""
        pickcode = (
            request.query_params.get("pickcode")
            or request.query_params.get("pc")
            or ""
        ).strip()
        if not is_valid_pickcode(pickcode):
            return Response(content="bad pickcode", status_code=400)
        filename = request.query_params.get("file_name") or request.query_params.get("filename") or ""
        peer = request.client.host if request.client is not None else ""
        loc = redirect_location(
            host=request.headers.get("host") or "",
            forwarded_host=request.headers.get("x-forwarded-host") or "",
            peer=peer,
            forwarded_for=request.headers.get("x-forwarded-for") or "",
            real_ip=request.headers.get("x-real-ip") or "",
            pickcode=pickcode,
            filename=filename,
            play_base=cfg.play_base,
            play_base_lan=cfg.play_base_lan,
            networks=cfg.lan_networks,
        )
        if loc:
            return RedirectResponse(url=loc, status_code=302)
        try:
            url = service.resolver.resolve(pickcode, sign_user_agent(request.headers.get("user-agent")))
        except Exception as exc:
            log.warning("115 直链解析失败 %s：%s", pickcode, exc)
            return Response(content=f"resolve failed: {exc}", status_code=502)
        return RedirectResponse(url=url, status_code=302)

    return app
