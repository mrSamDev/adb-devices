"""Provider discovery through the `devicefarm.build_providers` entry-point group."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from importlib.metadata import EntryPoint, entry_points
from typing import Final, cast

from devicefarm.build.providers import BuildSettings
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework

ENTRY_POINT_GROUP: Final = "devicefarm.build_providers"

type ProviderFactory = Callable[[BuildSettings], BuildProvider]


def installed_entry_points() -> tuple[EntryPoint, ...]:
    """Return the entry points registered by installed packages."""
    return tuple(entry_points(group=ENTRY_POINT_GROUP))


def _load(entry: EntryPoint, settings: BuildSettings) -> BuildProvider:
    # Plugin code is third-party, so its types are checked at runtime, not trusted.
    try:
        loaded: object = entry.load()
    except (ImportError, AttributeError) as err:
        raise ConfigInvalid(
            f"build plugin {entry.name!r} failed to import ({err}); fix or uninstall it",
            {"plugin": entry.name},
        ) from err
    if not callable(loaded):
        raise ConfigInvalid(
            f"build plugin {entry.name!r} must point at a factory function",
            {"plugin": entry.name},
        )
    factory: ProviderFactory = loaded
    provider: object = factory(settings)
    if not isinstance(getattr(provider, "framework", None), Framework) or not callable(
        getattr(provider, "build", None)
    ):
        raise ConfigInvalid(
            f"build plugin {entry.name!r} did not return a BuildProvider",
            {"plugin": entry.name},
        )
    return cast(BuildProvider, provider)


def discover_providers(
    settings: BuildSettings, entries: Iterable[EntryPoint]
) -> dict[Framework, BuildProvider]:
    """Load the allowlisted entry points and index their providers by framework.

    Only names in `settings.enabled_plugins` are imported; installing a package never
    runs its code unless the operator enabled it. Each entry point must resolve to a
    callable taking `BuildSettings`.

    Raises:
        ConfigInvalid: A plugin fails to import, is not a factory, returns something that
            is not a `BuildProvider`, or two plugins claim the same framework.
    """
    providers: dict[Framework, BuildProvider] = {}
    for entry in entries:
        if entry.name not in settings.enabled_plugins:
            continue
        provider = _load(entry, settings)
        if provider.framework in providers:
            raise ConfigInvalid(
                f"build plugin {entry.name!r} duplicates framework {provider.framework}; "
                "uninstall one of the two plugins",
                {"plugin": entry.name, "framework": provider.framework},
            )
        providers[provider.framework] = provider
    return providers
