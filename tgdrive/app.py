"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from a2wsgi import WSGIMiddleware
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .api import public as public_routes
from .api import ui
from .api.common import error_response
from .api.rest_v1 import create_rest_app
from .config import Settings, get_settings
from .core import Core
from .webdav import Bridge, build_webdav_app

STATIC = Path(__file__).parent / "static"
log = logging.getLogger(__name__)

CSP = ("default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' ws: wss:; frame-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'self'; form-action 'self'")


class LazyDav:
    """ASGI shim: the WSGI WebDAV app is built at startup (needs the running loop)."""

    def __init__(self):
        self.app = None
        self.core: Core | None = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        enabled = self.core and (await self.core.auth.webdav_settings()).get("enabled")
        if not self.app or not enabled:
            await Response("WebDAV is disabled", status_code=404)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("wsgidav").setLevel(logging.WARNING)
    core = Core(settings)
    dav = LazyDav()
    rest = create_rest_app(__version__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import asyncio
        await core.start()
        bridge = Bridge(asyncio.get_running_loop(), core.tg, core.inventory, core.files, core.auth, settings.staging_dir)
        core.inventory.on_change.append(lambda fid: bridge.invalidate(fid))
        dav.app = WSGIMiddleware(build_webdav_app(bridge), workers=16)
        dav.core = core
        try:
            yield
        finally:
            await core.stop()

    app = FastAPI(title="Telegram Drive", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.core = core
    rest.state.core = core

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        path = request.url.path
        if not path.startswith(("/dav", "/s/", "/api/v1")):
            resp.headers.setdefault("Content-Security-Policy", CSP)
            resp.headers.setdefault("X-Content-Type-Options", "nosniff")
            resp.headers.setdefault("Referrer-Policy", "same-origin")
            resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return resp

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        field = ".".join(str(p) for p in first.get("loc", [])[1:])
        return JSONResponse({"detail": f"{field}: {first.get('msg', 'invalid')}" if field else "Invalid request"},
                            status_code=422)

    @app.exception_handler(Exception)
    async def domain_error(request: Request, exc: Exception):
        resp = error_response(exc)
        if resp.status_code == 500:
            log.exception("Unhandled error on %s", request.url.path, exc_info=exc)
        return resp

    app.mount("/api/v1", rest)
    app.include_router(ui.public)
    app.include_router(ui.api)
    app.include_router(public_routes.router)
    app.add_api_websocket_route("/ws", ui.websocket_endpoint)
    app.mount("/dav", dav)

    @app.get("/api/telegram/qr.svg", include_in_schema=False)
    async def qr_svg(request: Request):
        await core.auth.require_ui(request)
        url = core.tg.auth.qr_url
        if not url:
            return Response(status_code=404)
        import io
        import segno
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="svg", scale=6, border=2, dark="#111827", light="#ffffff")
        return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"ok": True, "telegram": core.tg.auth.status}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith(("api/", "dav", "s/", "ws")):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    return app
