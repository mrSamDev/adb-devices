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


BEARER = "Bearer abcdef0123456789abcdef0123456789"
CHAINED_PATH = "/Users/operator/.secret-home/token.txt"


def hostile_app() -> FastAPI:
    app = failing_app()

    @app.get("/hostile")
    async def hostile() -> None:
        try:
            raise OSError(f"cannot read {CHAINED_PATH}")
        except OSError as cause:
            raise ArtifactRejectedError(
                f"rejected password=hunter2hunter2 {BEARER}\nERROR forged line\rCR forged",
                {"note": "password=detailsecret99\nERROR forged detail"},
            ) from cause

    @app.get("/unexpected")
    async def unexpected() -> None:
        try:
            raise OSError(f"cannot read {CHAINED_PATH}")
        except OSError as cause:
            raise RuntimeError("password=hunter2hunter2\nERROR forged line") from cause

    return app


@pytest.mark.parametrize("path", ["/hostile", "/unexpected"])
async def test_rendered_log_has_no_secret_host_path_or_forged_line(
    path: str, caplog: pytest.LogCaptureFixture
) -> None:
    transport = httpx.ASGITransport(app=hostile_app(), raise_app_exceptions=False)
    with caplog.at_level(logging.ERROR):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            await client.get(path)
    text = caplog.text
    assert text
    for leaked in ("hunter2hunter2", "detailsecret99", BEARER[7:], CHAINED_PATH, "Operator"):
        assert leaked not in text
    assert not [line for line in text.splitlines() if line.startswith(("ERROR forged", "CR forged"))]
    assert "\\nERROR forged" in text


async def test_server_side_fault_is_logged_with_code_and_cause_types(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger="devicefarm.api.errors"):
        await get("/server-fault")
    (record,) = caplog.records
    assert record.exc_info is None
    assert ArtifactRejectedError.code in caplog.text
    assert ROOT in caplog.text


async def test_logged_error_details_are_redacted(caplog: pytest.LogCaptureFixture) -> None:
    app = failing_app()

    @app.get("/detail-secret")
    async def detail_secret() -> None:
        raise ArtifactRejectedError("rejected", {"cmd": "login password=hunter2hunter2"})

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR, logger="devicefarm.api.errors"):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            await client.get("/detail-secret")
    assert "hunter2hunter2" not in caplog.text
    assert "cmd" in caplog.text


async def test_logged_message_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    app = failing_app()

    @app.get("/secret")
    async def secret() -> None:
        raise ArtifactRejectedError("rejected, password=hunter2hunter2", {})

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR, logger="devicefarm.api.errors"):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            await client.get("/secret")
    assert "hunter2hunter2" not in caplog.text


async def test_caller_side_fault_keeps_its_message_and_details() -> None:
    response = await get("/caller-fault")
    assert response.status_code == 400
    assert response.json()["error"]["details"] == {"path": "/work/x"}
    assert "outside the root" in response.json()["error"]["message"]
