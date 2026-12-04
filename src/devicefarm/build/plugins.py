"""Provider discovery through the `devicefarm.build_providers` entry-point group."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from importlib.metadata import EntryPoint, entry_points
from typing import Final

from devicefarm.build.providers import BuildSettings
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework

ENTRY_POINT_GROUP: Final = "devicefarm.build_providers"

type ProviderFactory = Callable[[BuildSettings], BuildProvider]


def installed_entry_points() -> tuple[EntryPoint, ...]:
    """Return the entry points registered by installed packages."""
    return tuple(entry_points(group=ENTRY_POINT_GROUP))


def discover_providers(
    settings: BuildSettings, entries: Iterable[EntryPoint]
) -> dict[Framework, BuildProvider]:
    """Load each entry point's factory and index the providers by framework.

    Each entry point must resolve to a callable taking `BuildSettings`.

    Raises:
        ConfigInvalid: Two plugins claim the same framework.
    """
    providers: dict[Framework, BuildProvider] = {}
    for entry in entries:
        factory: ProviderFactory = entry.load()
        provider = factory(settings)
        if provider.framework in providers:
            raise ConfigInvalid(
                f"build plugin {entry.name!r} duplicates framework {provider.framework}; "
                "uninstall one of the two plugins",
                {"plugin": entry.name, "framework": provider.framework},
            )
        providers[provider.framework] = provider
    return providers
