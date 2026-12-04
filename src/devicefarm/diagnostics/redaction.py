r"""Scrub secrets and personal data from device text before it is stored or shown.

Logcat is untrusted and routinely carries tokens, emails and phone numbers. Redaction
runs on every log artifact before it reaches the ArtifactStore.

Every pattern is bounded (quantifier limits, no nested unbounded repeats) and each line is
capped before matching, so hostile input cannot make matching super-linear. Patterns use
`[ \t]`, never `\s`, so a match cannot swallow a newline and merge lines.

Out of scope: base64, hex, split or otherwise encoded secrets, and free-form secrets with
no key name or recognisable prefix.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Final

REDACTED: Final = "[REDACTED]"
MAX_LINE_CHARS: Final = 4096
_TRUNCATION_MARK: Final = "...[line truncated]"

_PEM_BEGIN: Final = re.compile(r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END: Final = re.compile(r"-----END [A-Z ]{0,30}PRIVATE KEY(?: BLOCK)?-----")

# Header-style names whose whole value (to end of line) is secret, including spaces.
_WHOLE_VALUE: Final = re.compile(
    r"(\b(?:proxy-)?authorization|\b(?:set-)?cookie|\bx-[\w-]{1,30}-(?:key|token|secret|auth))"
    r"([ \t]{0,8}[=:][ \t]{0,8})[^\n]*",
    re.IGNORECASE,
)

# Long names may carry affixes (sessionToken, auth_token). Short ones (pin, sid, otp) must
# stand alone or follow `_`/`-`, so "shipping" and "sidebar" are left readable.
_KEY_NAME: Final = (
    r"(?:[\w-]{0,40}(?:token|secret|passw(?:or)?d|passphrase|pwd|api[ _-]?key|private[ _-]?key"
    r"|credential|signature)[\w-]{0,40}"
    r"|(?:[\w-]{0,40}[_-])?(?:pass|passcode|pin|otp|j?session(?:[_-]?id)?|sid))"
)
_KEY_VALUE: Final = re.compile(
    r"(?P<key>[\"']?\b" + _KEY_NAME + r"[\"']?[ \t]{0,8}[=:][ \t]{0,8})"
    r"(?:bearer[ \t]{1,8})?"
    r"(?:(?P<dq>\")(?:[^\"\\\n]|\\.){0,512}\"|(?P<sq>')(?:[^'\\\n]|\\.){0,512}'"
    r"|[^\s&\"',;}]{1,512})",
    re.IGNORECASE,
)
_URL_QUERY: Final = re.compile(
    r"([?&](?:auth|sig|signature|code|key|token)=)[^\s&\"']{1,512}", re.IGNORECASE
)
_URL_USERINFO: Final = re.compile(r"(://)[^/\s@]{1,128}(@)")
_BEARER: Final = re.compile(r"(\bBearer[ \t]{1,8})[\w.~+/=-]{1,2048}", re.IGNORECASE)

_WHOLE: Final = tuple(
    re.compile(p, re.IGNORECASE if p.startswith(r"(?<![\w.+-])") else 0)
    for p in (
        r"eyJ[\w-]{1,2048}\.eyJ[\w-]{1,2048}\.[\w-]{1,2048}",  # JWT
        r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,255}",
        r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,255}",
        r"\bsk-[A-Za-z0-9_-]{16,255}",
        r"\bAIza[\w-]{30,60}",
        r"\bxox[abprs]-[A-Za-z0-9-]{10,255}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"(?<![\w.+-])[\w.+-]{1,64}(?:@|%40)[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}",  # email
        r"(?<![\w.])\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}(?!\w)",  # international phone
        r"(?<![\w.:-])\(?\d{3}\)?[ .-]?\d{3}[ .-]\d{4}(?![\w:])",  # NANP, separated
        r"(?<![\w.:-])0\d{3,4}[ ]\d{5,6}(?![\w:])",  # UK-style national
        r"(?<![\w.:-])(?:0\d{10}|\d{10})(?![\w:.])",  # unseparated national
    )
)


def redact(text: str) -> str:
    """Return `text` with tokens, credentials, emails and phone numbers replaced."""
    return "\n".join(redact_lines(text.split("\n")))


def redact_lines(lines: Iterable[str]) -> list[str]:
    """Redact each line; a private-key block is replaced across the lines it spans.

    The output has one entry per input line, so callers can count lines before and after.
    An unterminated private-key block redacts to the end of input, which fails safe.
    """
    out: list[str] = []
    in_private_key = False
    for raw in lines:
        line = unicodedata.normalize("NFKC", raw)
        # The key markers are looked for before the cap so a BEGIN far along a long line
        # still hides the body lines that follow.
        if in_private_key or _PEM_BEGIN.search(line):
            in_private_key = _PEM_END.search(line) is None
            out.append(REDACTED)
        else:
            out.append(_redact_line(_cap(line)))
    return out


def _cap(line: str) -> str:
    if len(line) <= MAX_LINE_CHARS:
        return line
    return line[:MAX_LINE_CHARS] + _TRUNCATION_MARK


def _redact_key_value(match: re.Match[str]) -> str:
    quote = match.group("dq") or match.group("sq") or ""
    return match.group("key") + quote + REDACTED + quote


def _redact_line(line: str) -> str:
    line = _WHOLE_VALUE.sub(lambda m: m.group(1) + m.group(2) + REDACTED, line)
    line = _KEY_VALUE.sub(_redact_key_value, line)
    line = _URL_QUERY.sub(lambda m: m.group(1) + REDACTED, line)
    line = _URL_USERINFO.sub(lambda m: m.group(1) + REDACTED + m.group(2), line)
    line = _BEARER.sub(lambda m: m.group(1) + REDACTED, line)
    for pattern in _WHOLE:
        line = pattern.sub(REDACTED, line)
    return line
