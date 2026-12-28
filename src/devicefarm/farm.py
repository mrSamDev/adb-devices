"""Operator configuration and the process that serves the MCP tools over stdio."""

from __future__ import annotations

import os
import shutil
import tomllib
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from devicefarm.adapters.android_native import AndroidNativeAdapter
from devicefarm.adapters.ios_simulator import IosSimulatorAdapter
from devicefarm.adb.client import SubprocessAdbClient
from devicefarm.adb.runner import SubprocessRunner
from devicefarm.app import (
    ServerConfig,
    Wiring,
    build_core,
    maintenance,
    prepare_data_dir,
    prepare_private_dir,
)
from devicefarm.automation.foreground import UiAutomatorForeground
from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.service import UiAutomation
from devicefarm.build.docker import ContainerLimits
from devicefarm.build.files import create_exclusive
from devicefarm.build.ios import IosSimulatorProvider
from devicefarm.build.plugins import discover_providers, installed_entry_points
from devicefarm.build.providers import BuildRoots, BuildSettings
from devicefarm.clock import SystemClock
from devicefarm.config import load_repo_config
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework
from devicefarm.ios.client import SimulatorClient
from devicefarm.ios.runner import SubprocessSimulatorRunner
from devicefarm.mcp.server import restore_display_on_start, serve_stdio
from devicefarm.mcp.services import McpServices, ResetMode
from devicefarm.security.auth import BearerAuthenticator

if TYPE_CHECKING:
    from collections.abc import Mapping

    from devicefarm.app import FarmCore
    from devicefarm.config import RepoConfig
    from devicefarm.contracts.protocols import AdbClient, AppAdapter, BuildProvider, Clock

_ENV_REF_PREFIX = "env:"
_PLATFORM_MARKER = "platform"


class BuildSettingsFile(BaseModel):
    """`[build]` table: where builds run and how the container is limited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    worktree_root: Path
    gradle_image: str | None = None
    docker_bin: str = "docker"
    container_user: str = "1000:1000"
    cpus: Annotated[float, Field(gt=0)] = 2.0
    memory: str = "4g"
    pids: Annotated[int, Field(gt=0)] = 512
    gradle_network: str = "none"
    https_proxy: str | None = None
    gradle_cache_dir: Path | None = None


class FarmSettings(BaseModel):
    """The operator's TOML file for one MCP process.

    `tokens` maps each caller name to an `env:NAME` reference, never a literal. `caller` is
    the one name this process acts for; it must be a key of `tokens`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_dir: Path
    caller: str
    repo_config: Path
    tokens: dict[str, Annotated[str, Field(pattern=r"^env:[A-Z][A-Z0-9_]*$")]]
    build: BuildSettingsFile


def load_farm_settings(path: Path) -> FarmSettings:
    """Read and validate the operator file.

    Raises:
        ConfigInvalid: The file cannot be read, is not TOML, or fails validation; the
            message names the file and the first offending field.
    """
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as err:
        raise ConfigInvalid(f"cannot read {path}: {err.strerror}", {"path": str(path)}) from err
    except tomllib.TOMLDecodeError as err:
        raise ConfigInvalid(f"{path} is not valid TOML: {err}", {"path": str(path)}) from err
    try:
        return FarmSettings.model_validate(raw)
    except ValidationError as err:
        first = err.errors(include_input=False)[0]
        field = ".".join(str(part) for part in first["loc"]) or "document"
        raise ConfigInvalid(
            f"{path} is invalid at {field}: {first['msg']}", {"path": str(path), "field": field}
        ) from err


def resolve_tokens(settings: FarmSettings, environ: Mapping[str, str]) -> dict[str, SecretStr]:
    """Replace each `env:NAME` reference with the variable's value.

    Raises:
        ConfigInvalid: A referenced variable is unset or empty, or `caller` has no token.
    """
    if settings.caller not in settings.tokens:
        raise ConfigInvalid(
            f"caller {settings.caller!r} has no entry in [tokens]; add it or change caller",
            {"caller": settings.caller},
        )
    tokens: dict[str, SecretStr] = {}
    for name, reference in settings.tokens.items():
        variable = reference.removeprefix(_ENV_REF_PREFIX)
        value = environ.get(variable)
        if not value:
            raise ConfigInvalid(
                f"token for caller {name!r} refers to {variable}, which is unset or empty; "
                "export it in the environment the server starts with",
                {"caller": name, "variable": variable},
            )
        tokens[name] = SecretStr(value)
    return tokens


@dataclass(frozen=True, slots=True)
class McpFarm:
    """The MCP tools' backends plus what the process must keep running beside them."""

    services: McpServices
    core: FarmCore
    config: ServerConfig
    callers: frozenset[str]


def builds_root(data_dir: Path) -> Path:
    """Where published builds live; the `AdbClient` may install only from here."""
    return data_dir.resolve() / "builds"


def _claim_data_dir(data_dir: Path, framework: Framework) -> None:
    """Mark `data_dir` with its platform and refuse it for the other one.

    A registry holding both would offer one platform's devices to the other platform's client.
    A database without a marker was written before simulators were supported, so it is Android.
    """
    platform = "ios" if framework is Framework.IOS_SIMULATOR else "android"
    marker = data_dir / _PLATFORM_MARKER
    if marker.exists():
        used_by = marker.read_text(encoding="utf-8")
    else:
        used_by = "android" if (data_dir / "devicefarm.db").exists() else platform
    if used_by != platform:
        raise ConfigInvalid(
            f"data_dir {data_dir} belongs to the other platform ({used_by[:20]}); "
            f"give the {platform} farm its own data_dir",
            {"path": str(data_dir), "field": "data_dir"},
        )
    if not marker.exists():
        create_exclusive(marker, platform.encode())


def build_providers(
    settings: FarmSettings, framework: Framework, data_dir: Path, euid: int
) -> Mapping[Framework, BuildProvider]:
    """The build providers for `framework`'s platform, with their private output and log roots.

    Both entry points call this before the database is opened, so it also claims `data_dir`.

    Raises:
        ConfigInvalid: An Android farm has no `build.gradle_image`, a root is unsafe, or
            `data_dir` was used by the other platform.
    """
    _claim_data_dir(data_dir, framework)
    build = settings.build
    roots = BuildRoots(
        worktree_root=build.worktree_root,
        output_root=prepare_private_dir(data_dir / "outputs", euid),
        log_root=prepare_private_dir(data_dir / "build-logs", euid),
    )
    if framework is Framework.IOS_SIMULATOR:
        return {framework: IosSimulatorProvider(roots)}
    if build.gradle_image is None:
        raise ConfigInvalid(
            "build.gradle_image is required for Android apps; see docker/gradle/README.md",
            {"field": "build.gradle_image"},
        )
    return discover_providers(
        BuildSettings(
            worktree_root=roots.worktree_root,
            output_root=roots.output_root,
            log_root=roots.log_root,
            docker_bin=build.docker_bin,
            gradle_image=build.gradle_image,
            container_user=build.container_user,
            limits=ContainerLimits(build.cpus, build.memory, build.pids),
            gradle_network=build.gradle_network,
            https_proxy=build.https_proxy,
            gradle_cache_root=(
                None
                if build.gradle_cache_dir is None
                else prepare_private_dir(build.gradle_cache_dir, euid)
            ),
        ),
        installed_entry_points(),
    )


def app_adapter(config: RepoConfig) -> AppAdapter:
    """The adapter for the app's framework; `app.framework` also picks the platform."""
    if config.app.framework is Framework.IOS_SIMULATOR:
        return IosSimulatorAdapter.from_repo_config(config)
    return AndroidNativeAdapter.from_repo_config(config)


def _tool(name: str, environ: Mapping[str, str]) -> Path | None:
    found = shutil.which(name, path=environ.get("PATH", ""))
    return None if found is None else Path(found)


async def device_client(settings: FarmSettings, environ: Mapping[str, str]) -> AdbClient:
    """The device client for the app's platform; it installs only from `builds_root`.

    Only that platform's tools are looked up: `adb`, or `xcrun` and optionally `axe`.

    Raises:
        ConfigInvalid: The repo config is invalid, or `adb` or `xcrun` is not on PATH.
    """
    config = await load_repo_config(settings.repo_config)
    bundle_root = builds_root(settings.data_dir)
    if config.app.framework is Framework.IOS_SIMULATOR:
        xcrun = _tool("xcrun", environ)
        if xcrun is None:
            raise ConfigInvalid("xcrun is not on PATH; install Xcode", {"tool": "xcrun"})
        runner = SubprocessSimulatorRunner(xcrun, _tool("axe", environ), environ)
        return SimulatorClient(runner, bundle_root)
    adb = _tool("adb", environ)
    if adb is None:
        raise ConfigInvalid("adb is not on PATH; install platform-tools", {"tool": "adb"})
    env = {"PATH": environ.get("PATH", ""), "HOME": environ["HOME"]}
    return SubprocessAdbClient(SubprocessRunner(adb, env), bundle_root)


def mcp_services(core: FarmCore, adb: AdbClient, clock: Clock, adapter: AppAdapter) -> McpServices:
    """Wire the MCP tools' backends onto the core that REST shares."""
    inspector = UiAutomatorInspector(adb, clock)
    api = core.services
    return McpServices(
        leases=api.leases,
        registry=api.registry,
        runner=api.runner,
        jobs=api.jobs,
        artifacts=api.artifacts,
        audit=api.audit,
        sessions_conn=api.sessions_conn,
        adb=adb,
        automation=UiAutomation(adb, inspector, adapter),
        display=core.display,
        adapter=adapter,
        inspector=inspector,
        clock=clock,
        foreground=UiAutomatorForeground(adb),
        reset_modes=frozenset({ResetMode.CLEAR_DATA}),
        records=core.records,
        locks=core.locks,
    )


async def open_mcp(
    stack: AsyncExitStack,
    settings: FarmSettings,
    environ: Mapping[str, str],
    adb: AdbClient,
    clock: Clock,
) -> McpFarm:
    """Build every service the MCP tools use; connections close with `stack`.

    `adb` must install only from `builds_root(settings.data_dir)`.
    """
    tokens = resolve_tokens(settings, environ)
    config = ServerConfig(tokens=tokens, data_dir=settings.data_dir)
    adapter = app_adapter(await load_repo_config(settings.repo_config))
    euid = os.geteuid()
    data_dir = prepare_data_dir(config.data_dir, euid)
    providers = build_providers(settings, adapter.framework, data_dir, euid)
    wiring = Wiring(
        adb, clock, providers, BearerAuthenticator(dict(tokens)), frozenset(tokens), euid
    )
    core = await build_core(stack, config, wiring)
    services = mcp_services(core, adb, clock, adapter)
    return McpFarm(services, core, config, frozenset(tokens))


async def run_mcp(settings: FarmSettings, environ: Mapping[str, str]) -> None:
    """Serve the MCP tools for `settings.caller` over stdio until the client leaves.

    Starts the build workers, the discovery loop and the lease-expiry sweep alongside, and
    restores any display override a crashed run left on a phone before the first reservation.
    """
    adb = await device_client(settings, environ)
    async with AsyncExitStack() as stack:
        farm = await open_mcp(stack, settings, environ, adb, SystemClock())
        await restore_display_on_start(farm.core.display)
        async with (
            farm.core.runner.running(),
            maintenance(farm.config, farm.core.services, farm.core.discovery),
        ):
            await serve_stdio(farm.services, settings.caller, farm.callers)
