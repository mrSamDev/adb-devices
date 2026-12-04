from __future__ import annotations

import time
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
    "SYNTHaaaa2",
    "SYNTHjson01",
    "SYNTHsessiontok1",
    "SYNTHauthtok2",
    "U1lOVEg6c3ludGg=",
    "SYNTHcookie1",
    "SYNTHcookie2",
    "SYNTHcustomkey3",
    "SYNTHauth4",
    "SYNTHsig5",
    "SYNTHcode6",
    "SYNTHkey7",
    "SYNTHurlpass8",
    "SYNTH two words",
    "synth.user",
    "synth2.user",
    "07700 900123",
    "5551234567",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_seeded_secret_is_removed(secret: str) -> None:
    assert secret not in redact(SEEDED)


def test_non_secret_text_is_preserved() -> None:
    out = redact(SEEDED)
    assert "pid 4120 at 10:15:01.800" in out
    assert "user=demo" in out
    assert "lang=en" in out
    assert "page=2" in out
    assert "next=ok" in out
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


def _runtime_secrets() -> list[str]:
    # Assembled at run time so no scanner-recognisable literal sits in the repo.
    return [
        "AI" + "za" + "SyB" * 12,
        "sk_" + "live_" + "SYNTH0123456789abcdef",
        "xo" + "xb-" + "0123456789-SYNTHabcdef",
    ]


@pytest.mark.parametrize("secret", _runtime_secrets())
def test_vendor_key_is_removed(secret: str) -> None:
    assert secret not in redact(f"D Net: using {secret} now")


def test_pem_private_key_block_is_removed_across_lines() -> None:
    begin = "-----BEGIN " + "PRIVATE KEY-----"
    end = "-----END " + "PRIVATE KEY-----"
    out = redact(f"before\n{begin}\nSYNTHkeybody\n{end}\nafter")
    assert "SYNTHkeybody" not in out
    assert out.splitlines()[0] == "before"
    assert out.splitlines()[-1] == "after"


def test_redaction_never_merges_lines() -> None:
    text = "password=\nSYNTHnextline\nBearer\ntok"
    assert redact(text).count("\n") == text.count("\n")


def test_overlong_line_is_capped() -> None:
    out = redact("x" * 100_000)
    assert len(out) < 10_000


@pytest.mark.parametrize(
    "hostile",
    [
        "a." * 500_000,
        "a-" * 500_000,
        "a@" * 500_000,
        "+1 " * 300_000,
        "(" * 1_000_000,
        "0" * 1_000_000,
        "password=" * 100_000,
        "x-" * 500_000 + "token",
        "https://" * 100_000,
        ("-----BEGIN " + "PRIVATE KEY-----\n") * 50_000,
        "a.\n" * 300_000,
    ],
)
def test_hostile_megabyte_inputs_redact_quickly(hostile: str) -> None:
    started = time.monotonic()
    redact(hostile)
    assert time.monotonic() - started < 5.0


@pytest.mark.parametrize(
    ("line", "leaked"),
    [
        ('{"token":"abc\\"def ghi"}', "ghi"),
        ('password = "a\\"b cdef"', "cdef"),
        ("pass=SYNTHp1 passcode=SYNTHp2 pin=SYNTHp3 otp: SYNTHp4", "SYNTHp"),
        ("session=SYNTHs1 sid=SYNTHs2 user_pin=SYNTHs3", "SYNTHs"),
        ('"api key": "SYNTHk1" api key=SYNTHk2', "SYNTHk"),
        ("call (555)123-4567 now", "123-4567"),
        ("mail user%40example.com now", "example.com"),
        ("mail USER%40EXAMPLE.COM now", "EXAMPLE"),
        (
            "-----BEGIN "
            + "PGP PRIVATE KEY BLOCK-----\nSYNTHpgpbody\n-----END PGP PRIVATE KEY BLOCK-----",
            "SYNTHpgpbody",
        ),
    ],
)
def test_review_bypass_is_closed(line: str, leaked: str) -> None:
    assert leaked not in redact(line)


def test_private_key_begin_past_the_line_cap_still_redacts_the_body() -> None:
    begin = "-----BEGIN " + "PRIVATE KEY-----"
    out = redact("x" * 10_000 + begin + "\nSYNTHbody\n-----END " + "PRIVATE KEY-----\nafter")
    assert "SYNTHbody" not in out
    assert out.splitlines()[-1] == "after"


@pytest.mark.parametrize("line", ["spinner=3 shipping=fast", "compass=north", "sidebar=open"])
def test_short_key_names_do_not_match_inside_other_words(line: str) -> None:
    assert redact(line) == line


@pytest.mark.parametrize(
    ("line", "leaked"),
    [
        ("passphrase=SYNTHa1", "SYNTHa1"),
        ("passphrase: SYNTHa2", "SYNTHa2"),
        ("sessionId=SYNTHa3", "SYNTHa3"),
        ("JSESSIONID=SYNTHa4", "SYNTHa4"),
        ("session_id=SYNTHa5 session-id: SYNTHa6", "SYNTHa5"),
        ("token: Bearer SYNTHa7", "SYNTHa7"),
        ('"access_token": "Bearer SYNTHa8"', "SYNTHa8"),
    ],
)
def test_camel_case_names_and_bearer_values_are_redacted(line: str, leaked: str) -> None:
    assert leaked not in redact(line)


@pytest.mark.parametrize(
    "line",
    ["shipping=1", "sidebar=1", "pinned=1", "compass=1", "bypass=1", "mypin=1", "sessions=1"],
)
def test_similar_looking_names_stay_readable(line: str) -> None:
    assert redact(line) == line


@pytest.mark.parametrize(
    "hostile",
    [
        "session" * 150_000,
        "passphrase" * 100_000,
        "x_" * 500_000 + "pin",
        "token: Bearer " * 70_000,
        "Bearer " * 150_000,
        "jsessionid " * 100_000,
    ],
)
def test_changed_patterns_stay_fast_on_hostile_lines(hostile: str) -> None:
    started = time.monotonic()
    redact(hostile)
    assert time.monotonic() - started < 5.0
