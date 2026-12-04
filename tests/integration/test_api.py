from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from devicefarm.contracts.errors import BuildFailed, ConfigInvalid
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import ArtifactMeta
from devicefarm.contracts.states import ArtifactKind, Framework
from devicefarm.testing.fakes import FakeBuildProvider
from tests.integration.api_farm import ALICE, APK, BOB, SHA, Farm
from tests.integration.test_job_runner import GatedProvider

pytestmark = pytest.mark.integration


def build_body(worktree: Path, **overrides: object) -> dict[str, object]:
    return {
        "framework": "prebuilt",
        "commit_sha": SHA,
        "worktree": str(worktree),
        "timeout_seconds": 60,
        "project_file": "app.apk",
    } | overrides


async def test_health_and_ready_with_a_token(farm: Farm) -> None:
    health = await farm.client.get("/health", headers=farm.as_(ALICE))
    ready = await farm.client.get("/ready", headers=farm.as_(ALICE))
    assert (health.json(), ready.json()) == ({"status": "ok"}, {"status": "ready"})


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/health"),
        ("GET", "/ready"),
        ("GET", "/devices"),
        ("POST", "/sessions"),
        ("POST", "/sessions/s/heartbeat"),
        ("DELETE", "/sessions/s"),
        ("POST", "/builds"),
        ("GET", "/builds/b"),
        ("GET", "/builds/b/log"),
        ("GET", "/jobs/j"),
        ("POST", "/jobs/j/cancel"),
        ("GET", "/artifacts/a"),
        ("GET", "/artifacts/a/content"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("GET", "/no/such/route"),
        ("PUT", "/devices"),
    ],
)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-wrong-token-wrong-token-1234"},
        {"Authorization": f"Basic {ALICE}"},
        {"Authorization": ""},
    ],
)
async def test_every_request_without_a_valid_token_is_401(
    farm: Farm, method: str, path: str, headers: dict[str, str]
) -> None:
    response = await farm.client.request(method, path, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    error = response.json()["error"]
    assert error["code"] == "unauthorized"
    assert set(error) == {"code", "message", "details"}
    assert ALICE not in response.text


async def test_tokens_never_reach_the_logs(farm: Farm, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await farm.client.get("/devices", headers=farm.as_(ALICE))
    await farm.client.get("/devices", headers=farm.as_("x" * 40 + BOB))
    await farm.client.post("/sessions", json={"device_id": "nope"}, headers=farm.as_(ALICE))
    assert ALICE not in caplog.text
    assert BOB not in caplog.text


async def test_a_rejected_request_changes_nothing(farm: Farm) -> None:
    await farm.client.post("/sessions", json={"device_id": "dev-pixel_7"})
    assert await farm.rows("SELECT * FROM sessions") == []
    assert await farm.rows("SELECT * FROM audit_events") == []


async def test_devices_lists_registry(farm: Farm) -> None:
    response = await farm.client.get("/devices", headers=farm.as_(ALICE))
    assert [d["model"] for d in response.json()] == ["SM-A356B", "Pixel 7"]
    assert {d["status"] for d in response.json()} == {"available"}


async def test_session_lifecycle_is_owned_and_audited(farm: Farm) -> None:
    reserve = await farm.client.post(
        "/sessions", json={"device_id": "dev-pixel_7"}, headers=farm.as_(ALICE)
    )
    assert reserve.status_code == 201
    session_id = reserve.json()["session_id"]
    assert reserve.json()["lease"]["device_id"] == "dev-pixel_7"

    foreign = await farm.client.post(f"/sessions/{session_id}/heartbeat", headers=farm.as_(BOB))
    assert foreign.status_code == 403
    assert foreign.json()["error"]["code"] == "session_forbidden"
    assert "alice" not in foreign.text
    foreign_release = await farm.client.delete(f"/sessions/{session_id}", headers=farm.as_(BOB))
    assert foreign_release.status_code == 403

    beat = await farm.client.post(f"/sessions/{session_id}/heartbeat", headers=farm.as_(ALICE))
    assert beat.status_code == 200
    released = await farm.client.delete(f"/sessions/{session_id}", headers=farm.as_(ALICE))
    assert released.json() == {"device_status": "available"}

    actions = await farm.rows("SELECT actor, action, session_id, device_id FROM audit_events")
    assert actions == [
        ("alice", "session.reserve", session_id, "dev-pixel_7"),
        ("bob", "session.heartbeat.denied", session_id, None),
        ("bob", "session.release.denied", session_id, None),
        ("alice", "session.heartbeat", session_id, "dev-pixel_7"),
        ("alice", "session.release", session_id, "dev-pixel_7"),
    ]


async def test_reserving_a_leased_device_is_409_with_the_error_shape(farm: Farm) -> None:
    await farm.client.post("/sessions", json={"device_id": "dev-pixel_7"}, headers=farm.as_(ALICE))
    again = await farm.client.post(
        "/sessions", json={"device_id": "dev-pixel_7"}, headers=farm.as_(BOB)
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "device_unavailable"
    assert again.json()["error"]["details"]["device_id"] == "dev-pixel_7"


async def test_automatic_reservation_by_criteria(farm: Farm) -> None:
    response = await farm.client.post(
        "/sessions", json={"criteria": {"min_api_level": 35}}, headers=farm.as_(ALICE)
    )
    assert response.json()["lease"]["device_id"] == "dev-galaxy_a35"


async def test_unknown_session_is_404(farm: Farm) -> None:
    response = await farm.client.delete("/sessions/nope", headers=farm.as_(ALICE))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "session_not_found"


async def test_validation_errors_use_the_error_shape_and_do_not_echo_input(farm: Farm) -> None:
    response = await farm.client.post(
        "/builds",
        json=build_body(Path("/x"), commit_sha="s3cret-not-a-sha", timeout_seconds=0),
        headers=farm.as_(ALICE),
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"]["error_count"] == 2
    assert "s3cret-not-a-sha" not in response.text


@pytest.mark.parametrize(
    "extra",
    [
        {"command": "rm -rf /"},
        {"shell": "id"},
        {"adb": ["shell", "id"]},
        {"project_file": "../../etc/passwd"},
        {"project_file": "/etc/passwd"},
    ],
)
async def test_build_body_refuses_unknown_fields_and_escaping_paths(
    farm: Farm, tmp_path: Path, extra: dict[str, object]
) -> None:
    response = await farm.client.post(
        "/builds", json=build_body(tmp_path) | extra, headers=farm.as_(ALICE)
    )
    assert response.status_code == 422
    assert await farm.rows("SELECT * FROM jobs") == []


async def test_build_is_accepted_then_polled_to_success(farm: Farm, tmp_path: Path) -> None:
    accepted = await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    assert accepted.status_code == 202
    assert accepted.json() == {"job_id": "job-1", "build_id": "build-1"}
    assert accepted.headers["location"] == "/jobs/job-1"
    await farm.runner.join()

    job = await farm.client.get("/jobs/job-1", headers=farm.as_(ALICE))
    assert job.json()["state"] == "succeeded"
    build = (await farm.client.get("/builds/build-1", headers=farm.as_(ALICE))).json()
    assert build["commit_sha"] == SHA
    assert build["manifest"]["package_id"] == "org.example.app"
    assert build["job"]["state"] == "succeeded"
    assert "apk_path" not in build
    audit = await farm.rows("SELECT actor, action, build_id FROM audit_events")
    assert audit == [("alice", "build.submit", "build-1")]


@pytest.mark.parametrize(
    "build_provider",
    [
        FakeBuildProvider(
            Framework.PREBUILT, "org.example.app", APK, {}, BuildFailed("gradle exploded")
        )
    ],
    indirect=True,
)
async def test_failed_build_reports_code_and_has_no_log_yet(farm: Farm, tmp_path: Path) -> None:
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await farm.runner.join()
    job = (await farm.client.get("/jobs/job-1", headers=farm.as_(ALICE))).json()
    assert (job["state"], job["error_code"], job["error_message"]) == (
        "failed",
        "build_failed",
        "gradle exploded",
    )
    log = await farm.client.get("/builds/build-1/log", headers=farm.as_(ALICE))
    assert log.status_code == 404
    assert log.json()["error"]["code"] == "build_not_found"


async def test_build_log_is_redacted_when_served(farm: Farm, tmp_path: Path) -> None:
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await farm.runner.join()
    log_file = tmp_path / "store" / "builds" / "build-1" / "build.log"
    log_file.parent.chmod(0o700)
    log_file.chmod(0o600)
    log_file.write_text(
        "compiling\npassword=hunter2hunter2\nAuthorization: Bearer abcdef0123456789\n"
    )
    response = await farm.client.get("/builds/build-1/log", headers=farm.as_(ALICE))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "compiling" in response.text
    assert "hunter2hunter2" not in response.text
    assert "abcdef0123456789" not in response.text


async def test_unknown_build_and_job_are_404(farm: Farm) -> None:
    build = await farm.client.get("/builds/nope", headers=farm.as_(ALICE))
    job = await farm.client.get("/jobs/nope", headers=farm.as_(ALICE))
    assert (build.status_code, build.json()["error"]["code"]) == (404, "build_not_found")
    assert (job.status_code, job.json()["error"]["code"]) == (404, "job_not_found")


@pytest.mark.parametrize("build_provider", [GatedProvider()], indirect=True)
async def test_cancel_running_job_then_cancel_again_is_409(farm: Farm, tmp_path: Path) -> None:
    gate = farm.runner._providers[Framework.PREBUILT]  # to learn when it started
    assert isinstance(gate, GatedProvider)
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await gate.started.get()
    cancelled = await farm.client.post("/jobs/job-1/cancel", headers=farm.as_(ALICE))
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    assert gate.active == 0
    again = await farm.client.post("/jobs/job-1/cancel", headers=farm.as_(ALICE))
    assert again.status_code == 409
    assert again.json()["error"]["details"]["state"] == "cancelled"
    assert await farm.rows("SELECT actor, action FROM audit_events ORDER BY id") == [
        ("alice", "build.submit"),
        ("alice", "job.cancel"),
        ("alice", "job.cancel"),
        ("alice", "job.cancel_denied"),
    ]


@pytest.mark.parametrize("build_provider", [GatedProvider()], indirect=True)
async def test_full_queue_is_429_and_stores_nothing(farm: Farm, tmp_path: Path) -> None:
    gate = farm.runner._providers[Framework.PREBUILT]
    assert isinstance(gate, GatedProvider)
    first = await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await gate.started.get()
    queued = [
        await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(who))
        for who in (ALICE, ALICE, BOB)
    ]
    refused = await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(BOB))
    assert [r.status_code for r in (first, *queued)] == [202] * 4
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "job_queue_full"
    assert len(await farm.rows("SELECT id FROM jobs")) == 4
    gate.release.set()


async def test_artifact_metadata_and_content_are_served_as_downloads(
    farm: Farm, tmp_path: Path
) -> None:
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    record = await farm.artifacts.put(
        b"<svg onload=alert(1)>",
        ArtifactMeta(
            kind=ArtifactKind.SCREENSHOT,
            media_type="image/svg+xml",
            build_id=BuildId("build-1"),
            commit_sha=SHA,
        ),
    )
    meta = await farm.client.get(f"/artifacts/{record.id}", headers=farm.as_(ALICE))
    content = await farm.client.get(f"/artifacts/{record.id}/content", headers=farm.as_(ALICE))
    assert meta.json()["sha256"] == record.sha256
    assert meta.json()["meta"]["commit_sha"] == SHA
    assert content.content == b"<svg onload=alert(1)>"
    assert content.headers["content-disposition"].startswith("attachment")
    assert content.headers["x-content-type-options"] == "nosniff"


async def test_unknown_artifact_is_404(farm: Farm) -> None:
    response = await farm.client.get("/artifacts/art-9999", headers=farm.as_(ALICE))
    assert (response.status_code, response.json()["error"]["code"]) == (404, "artifact_not_found")


async def test_unsupported_method_uses_the_error_shape(farm: Farm) -> None:
    response = await farm.client.put("/devices", headers=farm.as_(ALICE))
    assert response.status_code == 405
    assert set(response.json()["error"]) == {"code", "message", "details"}


BREAK_AUDIT = (
    "CREATE TRIGGER no_audit BEFORE INSERT ON audit_events "
    "BEGIN SELECT RAISE(ABORT, 'audit disk full'); END"
)


async def test_oversized_declared_body_is_413_in_the_error_shape(farm: Farm) -> None:
    response = await farm.client.post(
        "/builds", content=b"x" * (64 * 1024 + 1), headers=farm.as_(ALICE)
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"
    assert response.json()["error"]["details"] == {"max_bytes": 64 * 1024}


async def test_body_with_a_false_content_length_is_still_bounded(farm: Farm) -> None:
    response = await farm.client.post(
        "/builds",
        content=b"x" * (64 * 1024 + 1),
        headers=farm.as_(ALICE) | {"Content-Length": "10"},
    )
    assert response.status_code == 413


async def test_body_without_a_length_is_bounded(farm: Farm) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(70):
            yield b"x" * 1024

    response = await farm.client.post("/builds", content=chunks(), headers=farm.as_(ALICE))
    assert response.status_code == 413
    assert await farm.rows("SELECT * FROM jobs") == []


async def test_oversized_body_without_a_token_is_401_not_read(farm: Farm) -> None:
    response = await farm.client.post("/builds", content=b"x" * (64 * 1024 + 1))
    assert response.status_code == 401


@pytest.mark.parametrize(
    "override",
    [
        {"worktree": "w" * 4097},
        {"worktree": ""},
        {"project_file": "a/" * 300},
        {"target_framework": "net9.0; rm -rf /"},
        {"target_framework": "n" * 65},
        {"target_framework": ""},
    ],
)
async def test_field_limits_are_422(
    farm: Farm, tmp_path: Path, override: dict[str, object]
) -> None:
    response = await farm.client.post(
        "/builds", json=build_body(tmp_path) | override, headers=farm.as_(ALICE)
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


async def test_a_plausible_target_framework_is_accepted(farm: Farm, tmp_path: Path) -> None:
    response = await farm.client.post(
        "/builds",
        json=build_body(tmp_path, target_framework="net9.0-android"),
        headers=farm.as_(ALICE),
    )
    assert response.status_code == 202


async def test_device_id_length_is_limited(farm: Farm) -> None:
    response = await farm.client.post(
        "/sessions", json={"device_id": "d" * 129}, headers=farm.as_(ALICE)
    )
    assert response.status_code == 422


@pytest.mark.parametrize("build_provider", [GatedProvider()], indirect=True)
async def test_one_token_cannot_starve_another(farm: Farm, tmp_path: Path) -> None:
    gate = farm.runner._providers[Framework.PREBUILT]
    assert isinstance(gate, GatedProvider)
    body = build_body(tmp_path)
    mine = [await farm.client.post("/builds", json=body, headers=farm.as_(ALICE)) for _ in range(4)]
    other = await farm.client.post("/builds", json=body, headers=farm.as_(BOB))
    assert [r.status_code for r in mine] == [202, 202, 202, 429]
    assert mine[3].json()["error"]["code"] == "caller_job_limit"
    assert other.status_code == 202
    gate.release.set()


@pytest.mark.parametrize(
    "build_provider",
    [
        FakeBuildProvider(
            Framework.PREBUILT,
            "org.example.app",
            APK,
            {},
            ConfigInvalid("worktree /srv/secret/repo escapes", {"path": "/srv/secret/repo"}),
        )
    ],
    indirect=True,
)
async def test_job_error_text_does_not_leak_host_paths(farm: Farm, tmp_path: Path) -> None:
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await farm.runner.join()
    response = await farm.client.get("/jobs/job-1", headers=farm.as_(ALICE))
    assert response.json()["error_code"] == "config_invalid"
    assert "/srv" not in response.text
    assert str(tmp_path) not in response.text


async def test_denied_attempts_are_audited(farm: Farm) -> None:
    reserve = await farm.client.post(
        "/sessions", json={"device_id": "dev-pixel_7"}, headers=farm.as_(ALICE)
    )
    session_id = reserve.json()["session_id"]
    await farm.client.delete(f"/sessions/{session_id}", headers=farm.as_(BOB))
    await farm.client.post("/jobs/ghost/cancel", headers=farm.as_(BOB))
    rows = await farm.rows(
        "SELECT actor, action, details_json FROM audit_events WHERE actor = 'bob' ORDER BY id"
    )
    assert rows == [
        ("bob", "session.release.denied", '{"code": "session_forbidden"}'),
        ("bob", "job.cancel", '{"job_id": "ghost"}'),
        ("bob", "job.cancel_denied", '{"code": "job_not_found", "job_id": "ghost"}'),
    ]


async def test_audit_failure_on_reserve_leaves_no_session_the_client_never_saw(
    farm: Farm,
) -> None:
    await farm.execute(BREAK_AUDIT)
    response = await farm.client.post(
        "/sessions", json={"device_id": "dev-pixel_7"}, headers=farm.as_(ALICE)
    )
    assert (response.status_code, response.json()["error"]["code"]) == (503, "audit_unavailable")
    assert await farm.rows("SELECT status, lease_id FROM devices WHERE id = 'dev-pixel_7'") == [
        ("available", None)
    ]
    assert await farm.rows("SELECT state FROM sessions") == [("released",)]


async def test_audit_failure_blocks_release_and_cancel_before_they_act(
    farm: Farm, tmp_path: Path
) -> None:
    reserve = await farm.client.post(
        "/sessions", json={"device_id": "dev-pixel_7"}, headers=farm.as_(ALICE)
    )
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await farm.execute(BREAK_AUDIT)
    release = await farm.client.delete(
        f"/sessions/{reserve.json()['session_id']}", headers=farm.as_(ALICE)
    )
    cancel = await farm.client.post("/jobs/job-1/cancel", headers=farm.as_(ALICE))
    assert (release.status_code, cancel.status_code) == (503, 503)
    assert await farm.rows("SELECT state FROM sessions") == [("active",)]
    assert await farm.rows("SELECT state FROM jobs WHERE id = 'job-1'") != [("cancelled",)]


@pytest.mark.parametrize("build_provider", [GatedProvider()], indirect=True)
async def test_audit_failure_on_submit_cancels_the_job_the_client_never_saw(
    farm: Farm, tmp_path: Path
) -> None:
    await farm.execute(BREAK_AUDIT)
    response = await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    assert response.status_code == 503
    assert await farm.rows("SELECT state FROM jobs") == [("cancelled",)]


@pytest.mark.parametrize("build_provider", [GatedProvider()], indirect=True)
async def test_another_callers_job_build_log_and_artifacts_look_like_missing_ones(
    farm: Farm, tmp_path: Path
) -> None:
    gate = farm.runner._providers[Framework.PREBUILT]  # to learn when it started
    assert isinstance(gate, GatedProvider)
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await gate.started.get()
    record = await farm.artifacts.put(
        b"png",
        ArtifactMeta(
            kind=ArtifactKind.SCREENSHOT,
            media_type="image/png",
            build_id=BuildId("build-1"),
            commit_sha=SHA,
        ),
    )
    attempts = [
        ("GET", "/jobs/job-1", "job_not_found"),
        ("POST", "/jobs/job-1/cancel", "job_not_found"),
        ("GET", "/builds/build-1", "build_not_found"),
        ("GET", "/builds/build-1/log", "build_not_found"),
    ]
    for method, path, code in attempts:
        response = await farm.client.request(method, path, headers=farm.as_(BOB))
        assert (response.status_code, response.json()["error"]["code"]) == (404, code), path
    for suffix in ("", "/content"):
        theirs = await farm.client.get(f"/artifacts/{record.id}{suffix}", headers=farm.as_(BOB))
        missing = await farm.client.get(f"/artifacts/art-9999{suffix}", headers=farm.as_(BOB))
        assert (theirs.status_code, theirs.json()["error"]["code"]) == (404, "artifact_not_found")
        assert theirs.json()["error"]["details"] == {"artifact_id": record.id}
        assert missing.json()["error"]["details"] == {"artifact_id": "art-9999"}
        assert "build-1" not in theirs.text
    assert await farm.rows("SELECT state FROM jobs") == [("running",)]
    mine = await farm.client.get("/jobs/job-1", headers=farm.as_(ALICE))
    assert mine.json()["state"] == "running"
    gate.release.set()


async def test_job_and_build_responses_carry_neither_payload_nor_worktree(
    farm: Farm, tmp_path: Path
) -> None:
    await farm.client.post("/builds", json=build_body(tmp_path), headers=farm.as_(ALICE))
    await farm.runner.join()
    for path in ("/jobs/job-1", "/builds/build-1"):
        body = (await farm.client.get(path, headers=farm.as_(ALICE))).text
        assert "payload_json" not in body, path
        assert str(tmp_path) not in body, path
    cancel = await farm.client.post("/jobs/job-1/cancel", headers=farm.as_(ALICE))
    assert "payload_json" not in cancel.text
    assert str(tmp_path) not in cancel.text
