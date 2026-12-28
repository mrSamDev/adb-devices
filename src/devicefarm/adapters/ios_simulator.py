"""`AppAdapter` for apps on iOS simulators, built from the app repo's `devicefarm.yaml`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from devicefarm.adapters.android_native import fill_route
from devicefarm.config import RepoConfig, TestIdAttribute
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework

if TYPE_CHECKING:
    from collections.abc import Sequence

    from devicefarm.contracts.models import UiNode

# Unverified against a real crash (needs hardware).
_CRASH_PATTERNS: Final = (
    r"[IEF] CoreFoundation: \*\*\* Terminating app due to uncaught exception",
)


class IosSimulatorAdapter:
    """Reads test IDs from the accessibility identifier, which arrives as `resource-id`.

    Args:
        route_url: URI template with a `{route}` placeholder, or `None` when the app repo
            declares no navigation block.
    """

    def __init__(self, route_url: str | None) -> None:
        self._route_url = route_url

    @classmethod
    def from_repo_config(cls, config: RepoConfig) -> IosSimulatorAdapter:
        """Build the adapter for `config.app`; the framework must be `ios-simulator`."""
        if config.app.framework is not Framework.IOS_SIMULATOR:
            raise ConfigInvalid(
                f"app.framework is {config.app.framework}, but this adapter serves "
                "ios-simulator apps; use the adapter for that framework",
                {"framework": str(config.app.framework)},
            )
        # On iOS `content-desc` holds a visible label, never an identifier.
        if config.selectors.test_id is TestIdAttribute.CONTENT_DESC:
            raise ConfigInvalid(
                "selectors.test_id: content-desc is not supported for ios-simulator; "
                "set accessibility identifiers and use auto",
                {"field": "selectors.test_id"},
            )
        route_url = config.navigation.route_url if config.navigation is not None else None
        return cls(route_url)

    @property
    def framework(self) -> Framework:
        """Framework this adapter understands."""
        return Framework.IOS_SIMULATOR

    @property
    def crash_patterns(self) -> Sequence[str]:
        """Log patterns that mark a crash."""
        return _CRASH_PATTERNS

    def test_id_of(self, node: UiNode) -> str | None:
        """Return the node's accessibility identifier, or `None` when it has none."""
        return node.resource_id

    def route_uri(self, route: str) -> str:
        """Return the URI that opens `route`.

        Raises:
            ConfigInvalid: The app repo has no `navigation.route_url`.
        """
        return fill_route(self._route_url, route)
