from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from narravant.main import app


@pytest.mark.asyncio
async def test_healthz():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "narravant"}


@pytest.mark.asyncio
async def test_api_version():
    version_file = Path(__file__).resolve().parents[2] / "VERSION"
    expected_version = version_file.read_text(encoding="utf-8").strip()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/api/v1/version")
    assert response.status_code == 200
    assert response.json() == {"version": expected_version, "name": "NARRAVANT"}
