"""Data that crosses module boundaries. Every model is frozen and rejects unknown fields."""

from __future__ import annotations

from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

from devicefarm.contracts.ids import ArtifactId, BuildId, SessionId
from devicefarm.contracts.states import ArtifactKind


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Bounds(_Contract):
    """Screen rectangle in physical pixels, as `uiautomator dump` reports it."""

    left: NonNegativeInt
    top: NonNegativeInt
    right: NonNegativeInt
    bottom: NonNegativeInt


class UiNode(_Contract):
    """One view in the hierarchy.

    Holds the raw Android attributes only; which one is the app's test ID is the
    AppAdapter's decision, because it differs per framework.
    """

    class_name: str
    resource_id: str | None = None
    text: str | None = None
    content_desc: str | None = None
    bounds: Bounds
    clickable: bool = False
    enabled: bool = True
    children: tuple[UiNode, ...] = ()


class UiHierarchy(_Contract):
    """Snapshot returned by an Inspector."""

    captured_at: AwareDatetime
    root: UiNode


class BuildRequest(_Contract):
    """Input to a BuildProvider.

    Paths come from validated config; `worktree` is mounted read-only and the APK
    must land under `output_dir`, which is outside any worktree.
    """

    build_id: BuildId
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    worktree: Path
    output_dir: Path
    timeout_seconds: PositiveInt
    project_file: str | None = None
    target_framework: str | None = None


class BuildOutput(_Contract):
    """What a provider produced. Checksum and manifest are computed by the build framework."""

    apk_path: Path
    log_path: Path
    toolchain: dict[str, str]


class ArtifactMeta(_Contract):
    """Caller-supplied description of an artifact; every artifact is tied to a build."""

    kind: ArtifactKind
    media_type: str
    build_id: BuildId
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    session_id: SessionId | None = None
    label: str | None = None


class ArtifactRecord(_Contract):
    """Stored artifact: the metadata plus what the store measured."""

    id: ArtifactId
    meta: ArtifactMeta
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: NonNegativeInt
    created_at: AwareDatetime
