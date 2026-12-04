import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI, WebSocket
from httpx import ASGITransport, AsyncClient

from narravant.api.desktop_session import DesktopSession, mount_desktop_ui
from narravant.desktop_runtime import WorkspaceBusy, workspace_lock
from narravant.main import APP_VERSION, BACKEND_ROOT

ORIGIN = "http://127.0.0.1:19876"
TOKEN = "s" * 64
AUTH = {"X-Narravant-Session": TOKEN}


@pytest.fixture
def desktop(tmp_path: Path):
    api = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    seen = []

    @api.get("/api/v1/probe")
    async def http_probe():
        seen.append("http")
        return {"ok": True}

    @api.websocket("/api/v1/probe")
    async def ws_probe(socket: WebSocket):
        seen.append("ws")
        await socket.accept()
        await socket.send_bytes(b"pcm")
        await socket.close()

    (tmp_path / "index.html").write_text("<html>Desktop</html>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/app.js").write_text("export {}")
    mount_desktop_ui(api, tmp_path)
    return DesktopSession(api, TOKEN, 19876), seen


async def test_desktop_http_checks_before_handler(desktop):
    app, seen = desktop
    async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
        for headers, status in (
            ({}, 401),
            ({"X-Narravant-Session": "incorrect"}, 401),
            ({**AUTH, "Origin": "http://127.0.0.1:19877"}, 403),
            ({**AUTH, "Host": "localhost:19876"}, 403),
            ({**AUTH, "Sec-Fetch-Site": "cross-site"}, 403),
        ):
            assert (await client.get("/api/v1/probe", headers=headers)).status_code == status
        assert seen == []
        response = await client.get("/api/v1/probe", headers={**AUTH, "Origin": ORIGIN})
        assert response.json() == {"ok": True}
        assert seen == ["http"]


async def test_desktop_websocket_checks_before_handler(desktop):
    app, seen = desktop

    async def connect(headers):
        all_headers = {"Host": "127.0.0.1:19876", **headers}
        scope = {
            "type": "websocket", "path": "/api/v1/probe", "scheme": "ws", "query_string": b"",
            "headers": [(key.lower().encode(), value.encode()) for key, value in all_headers.items()],
        }
        messages = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)
        return messages

    for headers in ({}, AUTH, {**AUTH, "Origin": "null"}, {**AUTH, "Origin": ORIGIN, "Host": "localhost:19876"}):
        assert (await connect(headers))[0]["type"] == "websocket.close"
    assert seen == []
    assert (await connect({**AUTH, "Origin": ORIGIN}))[1]["bytes"] == b"pcm"
    assert seen == ["ws"]


async def test_desktop_spa_navigation_and_security_headers(desktop):
    app, _ = desktop
    navigation = {**AUTH, "Accept": "text/html", "Sec-Fetch-Mode": "navigate"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
        page = await client.get("/analysis/work-1", headers=navigation)
        assert page.status_code == 200
        assert "<html>Desktop</html>" in page.text
        assert "ws://127.0.0.1:19876" in page.headers["Content-Security-Policy"]
        assert (await client.get("/analysis/new", headers=AUTH)).status_code == 404
        assert (await client.get("/assets/app.js", headers=AUTH)).status_code == 200
        for path in ("/api/v1/missing", "/assets/missing.js", "/docs", "/openapi.json", "/private.txt"):
            assert (await client.get(path, headers=navigation)).status_code == 404
        assert (await client.get("/analysis/new", headers={"Accept": "text/html"})).status_code == 401


def test_workspace_lock_releases_on_exit(tmp_path):
    with workspace_lock(tmp_path):
        with pytest.raises(WorkspaceBusy), workspace_lock(tmp_path):
            pytest.fail("second writer acquired the workspace")
    with workspace_lock(tmp_path):
        pass


async def test_real_sidecar_holds_workspace_until_stdin_eof(tmp_path):
    assets = tmp_path / "frontend"
    (assets / "assets").mkdir(parents=True)
    (assets / "index.html").write_text("<html>Desktop</html>")
    workspace = tmp_path / "workspace"
    token = "a" * 64
    frame = {
        "type": "launch", "protocolVersion": 1, "hostPid": os.getpid(), "workspaceRoot": str(workspace),
        "assetsDir": str(assets), "configDir": str(BACKEND_ROOT), "appVersion": APP_VERSION, "token": token,
    }
    children = []

    async def launch():
        env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "TEMP", "TMP") if name in os.environ}
        env["PYTHONPATH"] = str(BACKEND_ROOT / "src")
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "narravant.desktop_runtime", env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        children.append(child)
        child.stdin.write((json.dumps(frame) + "\n").encode())
        await child.stdin.drain()
        return child

    async def read(child):
        return json.loads(await asyncio.wait_for(child.stdout.readline(), 20))

    try:
        first = await launch()
        assert (await read(first))["type"] == "progress"
        ready = await read(first)
        assert ready["type"] == "ready", ready
        assert ready["version"] == APP_VERSION
        origin = f"http://127.0.0.1:{ready['port']}"
        async with AsyncClient(base_url=origin, trust_env=False, timeout=2) as client:
            assert (await client.get("/healthz")).status_code == 401
            assert (await client.get("/healthz", headers={"X-Narravant-Session": token})).json()["status"] == "ok"
            duplicate = await launch()
            assert await read(duplicate) == {"type": "failed", "code": "WORKSPACE_BUSY"}
            assert await asyncio.wait_for(duplicate.wait(), 10) == 1

            async def credential(kind, revision, state, **fields):
                request_id = str(uuid4())
                control = {"type": kind, "revision": revision, "requestId": request_id, **fields}
                first.stdin.write((json.dumps(control) + "\n").encode())
                await first.stdin.drain()
                assert await read(first) == {
                    "type": "credential", "revision": revision, "state": state, "requestId": request_id,
                }

            await credential("credential_prepare", 1, "prepared", key="synthetic-key")
            await credential("credential_apply", 1, "applied")
            await credential("credential_status", 1, "applied")
            await credential("credential_prepare", 2, "prepared", key=None)
            await credential("credential_abort", 2, "aborted")
            await credential("credential_prepare", 2, "aborted", key="synthetic-key-that-must-not-apply")
            request_id = str(uuid4())
            first.stdin.write((json.dumps({"type": "settings_status", "requestId": request_id}) + "\n").encode())
            await first.stdin.drain()
            models = await read(first)
            assert set(models) == {"type", "requestId", "text", "voice", "overrides"}
            assert models["requestId"] == request_id and models["type"] == "settings"
            first.stdin.close()
            assert await asyncio.wait_for(first.wait(), 10) == 0
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", ready["port"])
        assert json.loads((workspace / "current.json").read_text())["state_id"]
        with workspace_lock(workspace):
            pass
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
                await child.communicate()
