"""One process that serves the REST API and the MCP tools over HTTP on a single farm core."""

from __future__ import annotations

import ipaddress
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import uvicorn
from starlette.datastructures import Headers
from starlette.routing import Route

from devicefarm.adapters.android_native import AndroidNativeAdapter
from devicefarm.api.errors import error_response
from devicefarm.app import ServerConfig, create_app, prepare_data_dir
from devicefarm.clock import SystemClock
from devicefarm.config import load_repo_config
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.farm import (
    adb_client,
    build_providers,
    mcp_services,
    resolve_tokens,
)
from devicefarm.mcp.server import create_mcp_server, restore_display_on_start

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping
    from pathlib import Path

    from fastapi import FastAPI
    from starlette.routing import BaseRoute
    from starlette.types import ASGIApp, Receive, Scope, Send

    from devicefarm.app import FarmCore
    from devicefarm.contracts.protocols import AdbClient, Clock
    from devicefarm.farm import FarmSettings
    from devicefarm.security.auth import BearerAuthenticator


def require_loopback(host: str) -> None:
    """Refuse any bind address that is not this machine.

    The API speaks plain HTTP with bearer tokens, so reaching it from the network would
    expose the tokens; an operator who needs remote access puts a TLS proxy in front.

    Raises:
        ConfigInvalid: `host` is not `localhost` or a loopback IP address.
    """
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ConfigInvalid(
            f"host {host!r} is not a loopback address; bind 127.0.0.1 and put a TLS proxy "
            "in front for remote access",
            {"host": host},
        )


class _CallerOnly:
    """Lets a request through only when it carries the token of the one MCP caller.

    The MCP tools act for a single caller, so another caller's valid REST token must not
    reach them.
    """

    def __init__(self, app: ASGIApp, authenticator: BearerAuthenticator, caller: str) -> None:
        self._app = app
        self._authenticator = authenticator
        self._caller = caller

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        authorization = Headers(scope=scope).get("authorization")
        if self._authenticator.authenticate(authorization) != self._caller:
            denied = error_response(
                401,
                "unauthorized",
                "the MCP endpoint needs the bearer token of the configured MCP caller",
                headers={"WWW-Authenticate": "Bearer"},
            )
            await denied(scope, receive, send)
            return
        await self._app(scope, receive, send)


async def open_http_app(
    settings: FarmSettings,
    environ: Mapping[str, str],
    adb: AdbClient,
    clock: Clock,
    host: str,
) -> FastAPI:
    """Build the app serving REST at `/` and the MCP tools at `/mcp` on one farm core.

    Both front ends share the database connections, discovery loop, build workers and
    device locks, so a phone reserved through one is seen as reserved by the other. The
    MCP tools act for `settings.caller` and need that caller's token. The database and
    workers start with the app's lifespan.

    `adb` must install only from `builds_root(settings.data_dir)`. `host` is the bind
    address, which the MCP transport uses to restrict the `Host` header it accepts.

    Raises:
        ConfigInvalid: A token variable is unset, the app repo config is invalid, or a
            directory in `settings` is unsafe.
    """
    tokens = resolve_tokens(settings, environ)
    config = ServerConfig(tokens=tokens, data_dir=settings.data_dir)
    adapter = AndroidNativeAdapter.from_repo_config(await load_repo_config(settings.repo_config))
    euid = os.geteuid()
    providers = build_providers(settings, prepare_data_dir(config.data_dir, euid), euid)

    @asynccontextmanager
    async def mcp_routes(core: FarmCore) -> AsyncIterator[list[BaseRoute]]:
        await restore_display_on_start(core.display)
        server = create_mcp_server(
            mcp_services(core, adb, clock, adapter), settings.caller, frozenset(tokens)
        )
        mcp_app = server.streamable_http_app(host=host)
        # With no auth configured the SDK app has exactly one route, the MCP endpoint.
        endpoint = cast("Route", mcp_app.routes[0])
        guarded = _CallerOnly(endpoint.endpoint, core.services.authenticator, settings.caller)
        async with mcp_app.router.lifespan_context(mcp_app):
            yield [Route(endpoint.path, guarded)]

    return create_app(config, adb, clock, providers, mcp_routes)


async def run_http(
    settings: FarmSettings, environ: Mapping[str, str], adb_path: Path, host: str, port: int
) -> None:
    """Serve REST and MCP on `host:port` until the process is stopped.

    Raises:
        ConfigInvalid: `host` is not loopback, or the settings are unsafe.
    """
    require_loopback(host)
    app = await open_http_app(
        settings, environ, adb_client(settings, environ, adb_path), SystemClock(), host
    )
    # log_config=None keeps uvicorn on the logging set up by the entry point.
    await uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_config=None)).serve()
