"""Bearer-token authentication for the REST API.

Tokens are supplied by the caller (operator configuration); there is no default token,
so an unconfigured farm refuses to start instead of running open.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from typing import Final

from pydantic import SecretStr

from devicefarm.contracts.errors import ConfigInvalid

MIN_TOKEN_CHARS: Final = 32
_SCHEME: Final = "Bearer "
# Names become job and session owners. A leading '~' is excluded because the database marks
# jobs from before ownership existed as '~unowned'; no token may claim that identity.
_CALLER_NAME: Final = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class BearerAuthenticator:
    """Maps a presented bearer token to the caller name it was issued to.

    Args:
        tokens: Caller name to secret. The name becomes the audit actor and the session
            owner; the secret is never logged or included in an error.

    Raises:
        ConfigInvalid: No tokens, a caller name outside `[a-z0-9][a-z0-9_.-]{0,63}`, or a
            token shorter than `MIN_TOKEN_CHARS`.
    """

    def __init__(self, tokens: Mapping[str, SecretStr]) -> None:
        if not tokens:
            raise ConfigInvalid(
                "at least one API token must be configured; refusing to run unauthenticated"
            )
        for name, secret in tokens.items():
            if _CALLER_NAME.fullmatch(name) is None:
                raise ConfigInvalid(
                    f"caller name {name!r} must match [a-z0-9][a-z0-9_.-]{{0,63}}; rename it",
                    {"caller": name},
                )
            if len(secret.get_secret_value()) < MIN_TOKEN_CHARS:
                raise ConfigInvalid(
                    f"API token for {name!r} is shorter than {MIN_TOKEN_CHARS} characters; "
                    "generate a longer one",
                    {"caller": name},
                )
        # Digests have a fixed length, so comparison time does not depend on token length.
        self._digests = {
            name: _digest(secret.get_secret_value()) for name, secret in tokens.items()
        }

    def __repr__(self) -> str:
        return f"BearerAuthenticator(callers={sorted(self._digests)})"

    def authenticate(self, authorization: str | None) -> str | None:
        """Return the caller name for an `Authorization` header value, or None.

        Every configured token is compared, with no early exit, so response time does
        not reveal which caller's token matched or how much of it was right.
        """
        if authorization is None or not authorization.startswith(_SCHEME):
            return None
        presented = _digest(authorization.removeprefix(_SCHEME))
        caller: str | None = None
        for name, digest in self._digests.items():
            if hmac.compare_digest(presented, digest):
                caller = name
        return caller
