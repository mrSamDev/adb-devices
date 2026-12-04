"""Scrub secrets and personal data from device text before it is stored or shown.

Logcat is untrusted and routinely carries tokens, emails and phone numbers. Redaction
runs on every log artifact before it reaches the ArtifactStore.
"""

from __future__ import annotations

import re
from typing import Final

REDACTED: Final = "[REDACTED]"

# Patterns that replace the whole match.
_WHOLE: Final = tuple(
    re.compile(p)
    for p in (
        r"eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+",  # JWT
        r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}",
        r"\bsk-[A-Za-z0-9_-]{16,}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",  # email
        r"(?<![\w.])\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}(?!\w)",  # international phone
        r"(?<![\w.:-])\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w:])",  # NANP-style phone
    )
)

# Patterns whose last group is the secret value and the rest is kept for context.
_KEEP_PREFIX: Final = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(\bBearer\s+)[\w.~+/=-]+",
        r"(\b(?:access_token|refresh_token|id_token|token|api[_-]?key|apikey|secret|"
        r"client_secret|password|passwd|pwd)\s*[=:]\s*)[^\s&\"',;]+",
    )
)


def redact(text: str) -> str:
    """Return `text` with tokens, credentials, emails and phone numbers replaced."""
    for pattern in _KEEP_PREFIX:
        text = pattern.sub(lambda m: m.group(1) + REDACTED, text)
    for pattern in _WHOLE:
        text = pattern.sub(REDACTED, text)
    return text
