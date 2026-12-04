from __future__ import annotations

from pathlib import Path

import pytest

from devicefarm.diagnostics.redaction import REDACTED, redact

pytestmark = pytest.mark.unit

SEEDED = (Path(__file__).parents[1] / "fixtures" / "diagnostics" / "seeded_secrets.txt").read_text()
SECRETS = [
    "SYNTHETICtoken0123456789abcdef",
    "SYNTH-access-0001",
    "SYNTHpassw0rd!",
    "ghp_SYNTH0123456789abcdefghijklmnopqrst",
    "sk-SYNTH0123456789abcdefghij",
    "synthetic.user@example.invalid",
    "202 555 0143",
    "555-0178",
    "202-555-0199",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_seeded_secret_is_removed(secret: str) -> None:
    assert secret not in redact(SEEDED)


def test_non_secret_text_is_preserved() -> None:
    out = redact(SEEDED)
    assert "pid 4120 at 10:15:01.800" in out
    assert "user=demo" in out
    assert "lang=en" in out
    assert REDACTED in out


def test_logcat_timestamps_and_pids_are_not_phone_numbers() -> None:
    line = "12-04 10:15:03.871  4120  4120 E AndroidRuntime: FATAL EXCEPTION: main"
    assert redact(line) == line


def test_redaction_is_idempotent() -> None:
    once = redact(SEEDED)
    assert redact(once) == once


def test_jwt_is_removed() -> None:
    # Built at runtime so no JWT-shaped literal sits in the repo for secret scanners.
    jwt = ".".join(["eyJ" + "SYNTHhdr0123", "eyJ" + "SYNTHpayload0123", "SYNTHsig0123"])
    assert jwt not in redact(f"I Auth: jwt {jwt} end")
    assert redact(f"jwt {jwt} end") == f"jwt {REDACTED} end"
