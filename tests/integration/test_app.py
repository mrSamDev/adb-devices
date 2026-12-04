from __future__ import annotations

import httpx
import pytest

from devicefarm.app import create_app

pytestmark = pytest.mark.integration


async def test_health_reports_ok() -> None:
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
        response = await client.get("/health")
        missing = await client.get("/nope")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert missing.status_code == 404
