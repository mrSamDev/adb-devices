"""AppAdapter with native-Android conventions, parameterised by the app's package."""

from __future__ import annotations

from collections.abc import Sequence

from devicefarm.contracts.models import UiNode
from devicefarm.contracts.states import Framework


class FakeAppAdapter:
    """Reads test IDs from `resource-id` (`<package>:id/<name>`) and fills a route template.

    Args:
        package_id: App package; resource IDs of other packages are not test IDs.
        route_template: URI with a `{route}` placeholder.
    """

    def __init__(self, package_id: str, route_template: str) -> None:
        self._prefix = f"{package_id}:id/"
        self._route_template = route_template

    @property
    def framework(self) -> Framework:
        return Framework.ANDROID_NATIVE

    @property
    def crash_patterns(self) -> Sequence[str]:
        return (r"E AndroidRuntime: FATAL EXCEPTION",)

    def test_id_of(self, node: UiNode) -> str | None:
        if node.resource_id is None or not node.resource_id.startswith(self._prefix):
            return None
        return node.resource_id.removeprefix(self._prefix)

    def route_uri(self, route: str) -> str:
        return self._route_template.format(route=route)
