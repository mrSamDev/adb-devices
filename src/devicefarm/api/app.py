"""Application factory for the authenticated REST API."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from fastapi import FastAPI, Request, Response

from devicefarm.api.errors import error_response, install_error_handlers
from devicefarm.api.routes import router

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import aiosqlite

    from devicefarm.api.audit import AuditLog
    from devicefarm.contracts.protocols import AdbClient, ArtifactStore
    from devicefarm.discovery.registry import DeviceRegistry
    from devicefarm.jobs.runner import JobRunner
    from devicefarm.jobs.store import JobStore
    from devicefarm.scheduling.service import LeaseService
    from devicefarm.security.auth import BearerAuthenticator

BEARER_SCHEME: Final = "bearerAuth"
MAX_BODY_BYTES: Final = 64 * 1024


@dataclass(frozen=True, slots=True)
class ApiServices:
    """Everything the routes use, built by the caller.

    `lease_conn` serves `leases` and `registry`; `audit` and `sessions_conn` must each
    have a connection that nothing else writes through (see `AuditLog`).
    """

    authenticator: BearerAuthenticator
    leases: LeaseService
    registry: DeviceRegistry
    runner: JobRunner
    jobs: JobStore
    artifacts: ArtifactStore
    audit: AuditLog
    sessions_conn: aiosqlite.Connection
    adb: AdbClient


def create_api(services: ApiServices) -> FastAPI:
    """Build the API. Every request, including unknown paths, needs a valid bearer token."""
    app = FastAPI(title="devicefarm")
    app.state.services = services
    install_error_handlers(app)
    app.include_router(router)

    @app.middleware("http")
    async def require_token(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        caller = services.authenticator.authenticate(request.headers.get("authorization"))
        if caller is None:
            return error_response(
                401,
                "unauthorized",
                "a valid bearer token is required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.caller = caller
        if not await _read_bounded_body(request):
            return error_response(
                413,
                "request_too_large",
                f"request bodies are limited to {MAX_BODY_BYTES} bytes",
                {"max_bytes": MAX_BODY_BYTES},
            )
        return await call_next(request)

    app.openapi = lambda: _openapi(app)  # type: ignore[method-assign]  # FastAPI documents this override
    return app


async def _read_bounded_body(request: Request) -> bool:
    """Read the body, giving up past `MAX_BODY_BYTES`; False means it was too large.

    The declared length is only a hint (it can be absent or false), so the bytes actually
    received are counted. The body is handed back to the route through the request cache.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return False
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > MAX_BODY_BYTES:
            return False
    request._body = bytes(received)  # Starlette replays a cached body to the route
    return True


def _openapi(app: FastAPI) -> dict[str, Any]:
    if app.openapi_schema is not None:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi  # noqa: PLC0415  # needs the finished route table

    schema = get_openapi(title=app.title, version="1", routes=app.routes)
    schema["components"]["securitySchemes"] = {BEARER_SCHEME: {"type": "http", "scheme": "bearer"}}
    schema["security"] = [{BEARER_SCHEME: []}]
    app.openapi_schema = schema
    return schema
