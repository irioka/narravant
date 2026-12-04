"""Loopback-only session boundary and the desktop renderer's public files."""

import hmac
import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SESSION_HEADER = "x-narravant-session"
_UI_ROUTE = re.compile(r"/(?:analysis/[A-Za-z0-9_-]+)?")


class DesktopSession:
    def __init__(self, app: ASGIApp, token: str, port: int):
        self.app = app
        self.token = token.encode("ascii")
        self.host = f"127.0.0.1:{port}".encode()
        self.origin = b"http://" + self.host
        self.csp = (
            b"default-src 'self'; connect-src 'self' ws://" + self.host
            + b"; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:;"
            b" media-src 'self' blob:; object-src 'none'; frame-src 'none';"
            b" frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        hosts = []
        origins = []
        tokens = []
        fetch_sites = []
        for key, value in scope["headers"]:
            if key == b"host":
                hosts.append(value)
            elif key == b"origin":
                origins.append(value)
            elif key == SESSION_HEADER.encode():
                tokens.append(value)
            elif key == b"sec-fetch-site":
                fetch_sites.append(value)
        origin_ok = origins == [self.origin] or (kind == "http" and not origins)
        boundary_ok = hosts == [self.host] and origin_ok and fetch_sites in (
            [], [b"same-origin"], [b"none"],
        )
        authenticated = len(tokens) == 1 and hmac.compare_digest(tokens[0], self.token)
        if not (boundary_ok and authenticated):
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await Response(status_code=401 if boundary_ok else 403)(scope, receive, send)
            return

        # The application does not need to see the session credential.
        clean_scope = {**scope, "headers": [
            (key, value) for key, value in scope["headers"] if key != SESSION_HEADER.encode()
        ]}

        async def secure_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend([
                    (b"content-security-policy", self.csp),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                ])
                message = {**message, "headers": headers}
            await send(message)

        await self.app(clean_scope, receive, secure_send)


def mount_desktop_ui(app: FastAPI, assets_dir: Path) -> None:
    index = assets_dir / "index.html"
    if not index.is_file() or not (assets_dir / "assets").is_dir():
        raise ValueError("Desktop renderer build is incomplete")

    app.mount("/assets", StaticFiles(directory=assets_dir / "assets"), name="desktop-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def renderer(full_path: str, request: Request):
        if full_path in {"favicon.svg", "icons.svg"} and (assets_dir / full_path).is_file():
            return FileResponse(assets_dir / full_path, media_type="image/svg+xml")
        if (
            _UI_ROUTE.fullmatch(request.url.path)
            and request.headers.get("sec-fetch-mode") == "navigate"
            and "text/html" in request.headers.get("accept", "")
        ):
            return FileResponse(index, media_type="text/html")
        raise HTTPException(status_code=404)
