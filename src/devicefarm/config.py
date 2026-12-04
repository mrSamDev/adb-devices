"""Loader for a repo's `devicefarm.yaml`.

The file is configuration, never shell: every value is typed, paths must stay inside
the repo, and secrets may only be `env:NAME` references resolved at use time.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework


def _repo_relative(value: str) -> str:
    """Reject paths that could leave the repo before anything touches the filesystem.

    Symlink escapes need the real tree and are checked where the path is resolved.
    """
    path = PurePosixPath(value)
    if not value or path.is_absolute() or "\\" in value or ".." in path.parts:
        raise ValueError(f"must be a relative path inside the repo, got {value!r}")
    return value


def _has_route_placeholder(value: str) -> str:
    if "{route}" not in value:
        raise ValueError(f"route_url needs a {{route}} placeholder, got {value!r}")
    return value


RepoPath = Annotated[str, AfterValidator(_repo_relative)]
SecretRef = Annotated[str, Field(pattern=r"^env:[A-Z][A-Z0-9_]*$")]


class TestIdAttribute(StrEnum):
    """Which Android attribute carries the app's test ID; `auto` lets the adapter decide."""

    AUTO = "auto"
    RESOURCE_ID = "resource-id"
    CONTENT_DESC = "content-desc"


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AppSection(_Section):
    """`app:` block."""

    framework: Framework
    package_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")


class BuildSection(_Section):
    """`build:` block; project fields are optional because `prebuilt` needs none."""

    provider: Framework
    timeout_seconds: PositiveInt
    project_file: RepoPath | None = None
    target_framework: str | None = None


class NavigationSection(_Section):
    """`navigation:` block."""

    route_url: Annotated[str, AfterValidator(_has_route_placeholder)]
    paths_dir: RepoPath


class SetupSection(_Section):
    """`setup:` block; only secret references are accepted, never literals."""

    test_account: SecretRef | None = None


class SelectorsSection(_Section):
    """`selectors:` block."""

    test_id: TestIdAttribute = TestIdAttribute.AUTO


class DevicesSection(_Section):
    """`devices:` block."""

    min_api_level: PositiveInt | None = None


class RepoConfig(_Section):
    """Validated `devicefarm.yaml`."""

    app: AppSection
    build: BuildSection
    navigation: NavigationSection | None = None
    setup: SetupSection = SetupSection()
    selectors: SelectorsSection = SelectorsSection()
    inspectors: tuple[Literal["uiautomator", "webview"], ...] = ("uiautomator",)
    devices: DevicesSection = DevicesSection()


async def load_repo_config(path: Path) -> RepoConfig:
    """Read and validate `path`.

    Raises:
        ConfigInvalid: The file is missing, is not YAML, or fails validation. `details`
            names the file and, for validation errors, the first offending field.
    """
    try:
        text = await asyncio.to_thread(path.read_text, encoding="utf-8")
    except OSError as err:
        raise ConfigInvalid(f"cannot read {path}: {err.strerror}", {"path": str(path)}) from err
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as err:
        raise ConfigInvalid(f"{path} is not valid YAML", {"path": str(path)}) from err
    try:
        return RepoConfig.model_validate(raw)
    except ValidationError as err:
        first = err.errors()[0]
        field = ".".join(str(part) for part in first["loc"])
        raise ConfigInvalid(
            f"{path}: {field or 'document'}: {first['msg']}",
            {"path": str(path), "field": field, "error_count": err.error_count()},
        ) from err
