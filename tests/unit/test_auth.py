from __future__ import annotations

import hashlib
import hmac

import pytest
from pydantic import SecretStr

from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.security.auth import BearerAuthenticator

pytestmark = pytest.mark.unit

TOKEN_A = "a" * 40
TOKEN_B = "b" * 40


def make() -> BearerAuthenticator:
    return BearerAuthenticator({"alice": SecretStr(TOKEN_A), "bob": SecretStr(TOKEN_B)})


def test_valid_token_names_the_caller() -> None:
    auth = make()
    assert auth.authenticate(f"Bearer {TOKEN_A}") == "alice"
    assert auth.authenticate(f"Bearer {TOKEN_B}") == "bob"


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        f"Basic {TOKEN_A}",
        f"bearer-{TOKEN_A}",
        f"Bearer {TOKEN_A}x",
        f"Bearer {TOKEN_A[:-1]}",
        f"Bearer  {TOKEN_A}",
        f"Bearer {TOKEN_A} extra",
        "Bearer éé",
    ],
)
def test_anything_else_is_rejected(header: str | None) -> None:
    assert make().authenticate(header) is None


def test_no_tokens_means_no_access_rather_than_open_access() -> None:
    with pytest.raises(ConfigInvalid, match="at least one"):
        BearerAuthenticator({})


def test_short_tokens_are_refused_at_construction() -> None:
    with pytest.raises(ConfigInvalid, match="alice") as err:
        BearerAuthenticator({"alice": SecretStr("zq9-leak")})
    assert "zq9-leak" not in err.value.message


def test_repr_does_not_leak_tokens() -> None:
    assert TOKEN_A not in repr(make())


def test_every_token_is_compared_even_after_a_match(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[bytes] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        compared.append(b)
        return real(a, b)

    monkeypatch.setattr("devicefarm.security.auth.hmac.compare_digest", spy)
    assert make().authenticate(f"Bearer {TOKEN_A}") == "alice"
    assert sorted(compared) == sorted(
        hashlib.sha256(t.encode()).digest() for t in (TOKEN_A, TOKEN_B)
    )
    assert {len(d) for d in compared} == {32}


@pytest.mark.parametrize(
    "name",
    [
        "~unowned",
        "~alice",
        "",
        "Alice",
        "alice\n",
        "-alice",
        ".alice",
        "al ice",
        "alice/../bob",
        "a" * 65,
        "é",
    ],
)
def test_caller_names_outside_the_allowed_pattern_are_refused(name: str) -> None:
    with pytest.raises(ConfigInvalid, match="caller name") as err:
        BearerAuthenticator({name: SecretStr(TOKEN_A)})
    assert err.value.details == {"caller": name}


@pytest.mark.parametrize("name", ["alice", "ci.bot-1", "a_b", "0", "a" * 64])
def test_caller_names_inside_the_pattern_are_accepted(name: str) -> None:
    assert BearerAuthenticator({name: SecretStr(TOKEN_A)}).authenticate(f"Bearer {TOKEN_A}") == name
