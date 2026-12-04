from __future__ import annotations

import asyncio
import logging
import socket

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


def _unreadable() -> OSError:
    return OSError(f"cannot read {CHAINED_PATH}")


def hostile_app() -> FastAPI:
    app = failing_app()

    @app.get("/hostile")
    async def hostile() -> None:
        cause = _unreadable()
        raise ArtifactRejectedError(
            f"rejected password=hunter2hunter2 {BEARER}\nERROR forged line\rCR forged",
            {"note": "password=detailsecret99\nERROR forged detail"},
        ) from cause

    @app.get("/unexpected")
    async def unexpected() -> None:
        raise RuntimeError("password=hunter2hunter2\nERROR forged line") from _unreadable()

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
    assert not [
        line for line in text.splitlines() if line.startswith(("ERROR forged", "CR forged"))
    ]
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


HOSTILE_MESSAGE = f"password=hunter2hunter2 {BEARER}\nERROR forged line"


def crashing_app() -> FastAPI:
    app = failing_app()

    @app.get("/crash")
    async def crash() -> None:
        raise RuntimeError(HOSTILE_MESSAGE) from _unreadable()

    return app


def assert_generic_500(response: httpx.Response) -> None:
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "hunter2hunter2" not in response.text


async def test_unexpected_error_does_not_reraise_into_the_server() -> None:
    transport = httpx.ASGITransport(app=crashing_app(), raise_app_exceptions=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
        assert_generic_500(await client.get("/crash"))


async def test_uvicorn_log_has_no_secret_path_or_forged_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import uvicorn  # noqa: PLC0415  # only this test serves over a socket

    listening = asyncio.Event()

    class SignallingServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            listening.set()

    server = SignallingServer(
        uvicorn.Config(crashing_app(), host="127.0.0.1", port=0, log_config=None, lifespan="off")
    )
    with caplog.at_level(logging.DEBUG):
        serving = asyncio.create_task(server.serve())
        await asyncio.wait_for(listening.wait(), timeout=10)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            response = await client.get("/crash")
        server.should_exit = True
        await serving
    assert_generic_500(response)
    for leaked in ("hunter2hunter2", BEARER[7:], CHAINED_PATH):
        assert leaked not in caplog.text
    assert not [line for line in caplog.text.splitlines() if line.startswith("ERROR forged")]


async def test_cyclic_cause_chain_is_logged_and_finishes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = failing_app()

    @app.get("/cycle")
    async def cycle() -> None:
        first, second = RuntimeError("a"), RuntimeError("b")
        second.__cause__ = first
        first.__cause__ = second
        raise first

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            response = await asyncio.wait_for(client.get("/cycle"), timeout=5)
    assert response.status_code == 500
    assert "RuntimeError" in caplog.text


async def test_huge_message_is_capped_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    app = failing_app()

    @app.get("/huge")
    async def huge() -> None:
        raise RuntimeError("x" * 10_000_000)

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            await client.get("/huge")
    assert 0 < len(caplog.text) < 10_000


async def test_every_control_character_is_escaped_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = failing_app()
    controls = "\x0b\x0c\x85\u2028\u2029\x1b\x00\x9b"

    @app.get("/controls")
    async def controls_route() -> None:
        raise RuntimeError(f"a{controls}b")

    transport = httpx.ASGITransport(app=app)
    with caplog.at_level(logging.ERROR):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            await client.get("/controls")
    assert not any(ch in caplog.text for ch in controls)
    assert "\\x1b" in caplog.text


async def test_exception_whose_str_raises_still_gets_the_generic_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Unprintable(Exception):  # noqa: N818  # the name is the test's subject
        def __str__(self) -> str:
            raise ValueError("str failed")

    app = failing_app()

    @app.get("/unprintable")
    async def unprintable() -> None:
        raise Unprintable

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    with caplog.at_level(logging.ERROR):
        async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
            response = await client.get("/unprintable")
    assert response.status_code == 500
    assert "Unprintable" in caplog.text
