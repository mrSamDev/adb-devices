"""Contract test of the generated OpenAPI document.

Regenerate the golden file after an intentional API change with:
`DF_REGEN_OPENAPI=1 uv run pytest tests/integration/test_openapi.py`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.integration.api_farm import Farm

pytestmark = pytest.mark.integration

GOLDEN = Path(__file__).parents[1] / "fixtures" / "api" / "openapi.json"
METHODS = {"get", "post", "put", "patch", "delete"}


def operations(document: dict[str, object]) -> dict[tuple[str, str], dict[str, object]]:
    paths: dict[str, dict[str, dict[str, object]]] = document["paths"]  # type: ignore[assignment]  # shape asserted by tests below
    return {
        (method.upper(), path): operation
        for path, item in paths.items()
        for method, operation in item.items()
        if method in METHODS
    }


def test_schema_matches_the_golden_file(farm: Farm) -> None:
    document = farm.app.openapi()
    if os.environ.get("DF_REGEN_OPENAPI"):
        GOLDEN.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    assert document == json.loads(GOLDEN.read_text())


def test_documented_endpoints(farm: Farm) -> None:
    assert sorted(operations(farm.app.openapi())) == [
        ("DELETE", "/sessions/{session_id}"),
        ("GET", "/artifacts/{artifact_id}"),
        ("GET", "/artifacts/{artifact_id}/content"),
        ("GET", "/builds/{build_id}"),
        ("GET", "/builds/{build_id}/log"),
        ("GET", "/devices"),
        ("GET", "/health"),
        ("GET", "/jobs/{job_id}"),
        ("GET", "/ready"),
        ("POST", "/builds"),
        ("POST", "/jobs/{job_id}/cancel"),
        ("POST", "/sessions"),
        ("POST", "/sessions/{session_id}/heartbeat"),
    ]


def test_builds_are_asynchronous_and_everything_requires_a_bearer_token(farm: Farm) -> None:
    document = farm.app.openapi()
    responses: dict[str, object] = operations(document)[("POST", "/builds")]["responses"]  # type: ignore[assignment]  # asserted next
    assert "202" in responses
    assert "200" not in responses
    assert document["security"] == [{"bearerAuth": []}]
    assert document["components"]["securitySchemes"]["bearerAuth"] == {  # type: ignore[index]  # asserted shape
        "type": "http",
        "scheme": "bearer",
    }


def test_every_operation_documents_the_shared_error_shape(farm: Farm) -> None:
    document = farm.app.openapi()
    for (method, path), operation in operations(document).items():
        responses: dict[str, dict[str, object]] = operation["responses"]  # type: ignore[assignment]  # shape
        assert "401" in responses, f"{method} {path} does not document 401"
        content: dict[str, dict[str, dict[str, str]]] = responses["401"]["content"]  # type: ignore[assignment]  # shape
        assert content["application/json"]["schema"]["$ref"].endswith("/ErrorResponse")
    error = document["components"]["schemas"]["ErrorResponse"]  # type: ignore[index]  # shape
    assert error["required"] == ["error"]
    body = document["components"]["schemas"]["ErrorBody"]  # type: ignore[index]  # shape
    assert sorted(body["required"]) == ["code", "details", "message"]


def test_no_endpoint_or_field_accepts_a_raw_shell_or_adb_command(farm: Farm) -> None:
    text = json.dumps(farm.app.openapi()).lower()
    for forbidden in ("shell", "argv", '"command"', "adb_args", "exec"):
        assert forbidden not in text
    assert "/adb" not in text
