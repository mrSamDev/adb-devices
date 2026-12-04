from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".claude" / "hooks"))
import pre_tool_use as hook  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _on_a_wp_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    # Results must not depend on the branch the suite runs from.
    monkeypatch.setattr(hook.wp_guard, "active_wp", lambda: "04")


@pytest.mark.parametrize(
    "command",
    [
        "git commit -n -m x",
        "git commit -anm x",
        "git commit -m x -n",
        "git commit --no-verify -m x",
        "SKIP=wp-ownership git commit -m x",
        "git -c core.hooksPath=/dev/null commit -m x",
        "git config core.hookspath /tmp/none",
        "DF_WP=01 git commit -m x",
        "env DF_WP=03 uv run pre-commit run",
    ],
)
def test_hook_bypasses_are_blocked(command: str) -> None:
    assert hook.bash_violation(command) is not None


@pytest.mark.parametrize(
    "verb",
    [
        "shell",
        "exec-out",
        "exec-in",
        "push",
        "pull",
        "install",
        "install-multiple",
        "uninstall",
        "reboot",
        "root",
        "unroot",
        "remount",
        "tcpip",
        "usb",
        "forward",
        "reverse",
        "sideload",
        "disable-verity",
        "enable-verity",
        "emu",
    ],
)
@pytest.mark.parametrize(
    "template",
    [
        "adb {verb} x",
        "adb -s SYNTH0001 {verb} x",
        "/opt/platform-tools/adb -t 3 {verb}",
        "cd /tmp && adb {verb}",
        "echo $(adb {verb} y)",
        "true; adb -d {verb}",
    ],
)
def test_adb_device_verbs_in_command_position_are_blocked(template: str, verb: str) -> None:
    assert hook.bash_violation(template.format(verb=verb)) is not None


@pytest.mark.parametrize(
    "command",
    [
        'grep -rn "adb shell" docs/',
        'git commit -m "adb: push fix"',
        "cat /home/u/work/adb-devices/tools/x.py | grep push",
        "uv run pytest tests/unit/test_adb_parsers.py",
        "adb devices -l",
        "git commit -m 'contention fix' --amend",
        "uv run pre-commit run --all-files",
    ],
)
def test_harmless_commands_are_allowed(command: str) -> None:
    assert hook.bash_violation(command) is None


def _run_main(monkeypatch: pytest.MonkeyPatch, stdin: str) -> tuple[int, str]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    with pytest.raises(SystemExit) as caught:
        hook.main()
    return int(caught.value.code or 0), err.getvalue()


@pytest.mark.parametrize(
    ("stdin", "cause"),
    [
        ("not json", "JSONDecodeError"),
        ("[]", "must be a JSON object"),
        (json.dumps({"tool_name": "Bash", "tool_input": 5}), "tool_input must be"),
        (json.dumps({"tool_name": "Bash", "tool_input": {"command": 7}}), "command must be"),
        (json.dumps({"tool_name": "Write", "tool_input": {}}), "no file_path"),
        (
            # A path every WP may edit, so ownership passes and the malformed edits are hit.
            json.dumps(
                {"tool_name": "Edit", "tool_input": {"file_path": "tests/x.py", "edits": [1]}}
            ),
            "edits must be a list of objects",
        ),
    ],
)
def test_malformed_input_fails_closed(
    monkeypatch: pytest.MonkeyPatch, stdin: str, cause: str
) -> None:
    code, err = _run_main(monkeypatch, stdin)
    assert code == 2
    assert err.startswith("BLOCKED: hook error, failing closed: ")
    assert cause in err


def test_allowed_event_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    event = {"tool_name": "Bash", "tool_input": {"command": "git status"}}
    code, err = _run_main(monkeypatch, json.dumps(event))
    assert (code, err) == (0, "")


def test_blocked_event_exits_two_with_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    event = {"tool_name": "Bash", "tool_input": {"command": "git commit -n -m x"}}
    code, err = _run_main(monkeypatch, json.dumps(event))
    assert code == 2
    assert "hooks" in err


def test_edit_content_rules_still_apply() -> None:
    target = str(ROOT / "tests" / "unit" / "x.py")
    forbidden = "run(cmd, shell" + "=True)"
    assert hook.edit_violation({"file_path": target, "content": forbidden}) is not None
    assert hook.edit_violation({"file_path": target, "content": "x = 1"}) is None
