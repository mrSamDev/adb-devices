from __future__ import annotations

import logging

import httpx
import pytest
from fastapi import FastAPI

from devicefarm.api.errors import install_error_handlers
from devicefarm.artifacts.store import ArtifactRejectedError
from devicefarm.contracts.errors import ConfigInvalid

pytestmark = pytest.mark.unit

ROOT = "/srv/secret/artifact-root"


def failing_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/server-fault")
    async def server_fault() -> None:
        raise ArtifactRejectedError(f"artifact root {ROOT} is not private", {"root": ROOT})

    @app.get("/caller-fault")
    async def caller_fault() -> None:
        raise ConfigInvalid("worktree is outside the root", {"path": "/work/x"})

    return app


async def get(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=failing_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
        return await client.get(path)


async def test_server_side_fault_does_not_leak_message_or_details() -> None:
    response = await get("/server-fault")
    assert response.status_code == 500
    assert ROOT not in response.text
    assert response.json()["error"]["details"] == {}
    assert response.json()["error"]["code"] == ArtifactRejectedError.code


async def test_server_side_fault_is_logged_with_message_and_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger="devicefarm.api.errors"):
        response = await get("/server-fault")
    (record,) = caplog.records
    assert record.exc_info is not None
    assert record.exc_info[0] is ArtifactRejectedError
    assert ROOT in record.error_message  # type: ignore[attr-defined]  # LogRecord extra field
    assert record.error_details == {"root": ROOT}  # type: ignore[attr-defined]  # LogRecord extra field
    assert ROOT not in response.text


async def test_logged_message_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    app = failing_app()

    @app.get("/secret")
    async def secret() -> None:
        raise ArtifactRejectedError("rejected, password=hunter2hunter2", {})

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR, logger="devicefarm.api.errors"):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            await client.get("/secret")
    assert "hunter2hunter2" not in caplog.records[0].error_message  # type: ignore[attr-defined]  # extra field


async def test_caller_side_fault_keeps_its_message_and_details() -> None:
    response = await get("/caller-fault")
    assert response.status_code == 400
    assert response.json()["error"]["details"] == {"path": "/work/x"}
    assert "outside the root" in response.json()["error"]["message"]
