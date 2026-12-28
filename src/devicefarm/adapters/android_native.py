"""`AppAdapter` for Kotlin/Java apps, built from the app repo's `devicefarm.yaml`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from devicefarm.config import RepoConfig, TestIdAttribute
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework

if TYPE_CHECKING:
    from collections.abc import Sequence

    from devicefarm.contracts.models import UiNode

_CRASH_PATTERNS: Final = (r"E AndroidRuntime: FATAL EXCEPTION",)


def fill_route(route_url: str | None, route: str) -> str:
    """Put `route` into the `{route}` placeholder, literally.

    Raises:
        ConfigInvalid: `route_url` is `None` because the app repo declares no navigation.
    """
    if route_url is None:
        raise ConfigInvalid(
            "devicefarm.yaml has no navigation.route_url, so routes cannot be opened; "
            "add a navigation block",
            {"field": "navigation"},
        )
    return route_url.replace("{route}", route)


class AndroidNativeAdapter:
    """Reads test IDs from `resource-id` (`<package>:id/<name>`) or `content-desc`.

    Args:
        package_id: App package; resource IDs of other packages are not test IDs.
        route_url: URI template with a `{route}` placeholder, or `None` when the app repo
            declares no navigation block.
        test_id_attribute: Which attribute carries the test ID; `auto` means `resource-id`
            for native apps.
    """

    def __init__(
        self,
        package_id: str,
        route_url: str | None,
        test_id_attribute: TestIdAttribute = TestIdAttribute.AUTO,
    ) -> None:
        self._prefix = f"{package_id}:id/"
        self._route_url = route_url
        self._test_id_attribute = test_id_attribute

    @classmethod
    def from_repo_config(cls, config: RepoConfig) -> AndroidNativeAdapter:
        """Build the adapter for `config.app`; the framework must be `android-native`."""
        if config.app.framework is not Framework.ANDROID_NATIVE:
            raise ConfigInvalid(
                f"app.framework is {config.app.framework}, but this adapter serves "
                "android-native apps; use the adapter for that framework",
                {"framework": str(config.app.framework)},
            )
        route_url = config.navigation.route_url if config.navigation is not None else None
        return cls(config.app.package_id, route_url, config.selectors.test_id)

    @property
    def framework(self) -> Framework:
        """Framework this adapter understands."""
        return Framework.ANDROID_NATIVE

    @property
    def crash_patterns(self) -> Sequence[str]:
        """Logcat patterns that mark a crash."""
        return _CRASH_PATTERNS

    def test_id_of(self, node: UiNode) -> str | None:
        """Return the node's test ID, or `None` when it carries none of this app's."""
        if self._test_id_attribute is TestIdAttribute.CONTENT_DESC:
            return node.content_desc
        if node.resource_id is None or not node.resource_id.startswith(self._prefix):
            return None
        return node.resource_id.removeprefix(self._prefix)

    def route_uri(self, route: str) -> str:
        """Return the URI that opens `route`.

        Raises:
            ConfigInvalid: The app repo has no `navigation.route_url`.
        """
        return fill_route(self._route_url, route)
