"""Redaction of credentials in structured data before it is logged.

Services pass request headers, configuration and log fields through
:func:`redact` before they reach a log line, a trace or an error response.
"""

import re
from collections.abc import Mapping, Sequence
from typing import cast

REDACTED = "[REDACTED]"

# A field is a credential if one of the words of its name is one of these, or one of these
# plus "s" ("credentials", "cookies"). Words are split at "_", "-", ".", spaces and
# camelCase humps, so "x-api-key", "apiKey" and "session_cookie" match and "monkey" or
# "tokenizer" do not. "tokens" is left out on purpose: "input_tokens" and the like are
# counts, not credentials.
_SENSITIVE_WORDS = frozenset(
    {
        "key",
        "apikey",
        "credential",
        "secret",
        "token",
        "password",
        "passwd",
        "authorization",
        "cookie",
        "session",
    }
)
_PLURAL_EXCEPTIONS = frozenset({"tokens"})
# Counts are numbers about something, never the thing itself ("token_count").
_COUNT_WORDS = frozenset({"count", "counts"})
# Names AMP's services log on purpose, known to hold no credential: a session digest is a
# truncated SHA-256 of the session, which identifies it in logs but cannot be used as one.
_SAFE_NAMES = frozenset({"session_digest"})
_HUMP = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEPARATORS = re.compile(r"[^A-Za-z0-9]+")


def _words(name: str) -> list[str]:
    return [word.lower() for word in _SEPARATORS.split(_HUMP.sub("_", name)) if word]


def _is_sensitive(name: str) -> bool:
    words = _words(name)
    if "_".join(words) in _SAFE_NAMES or (words and words[-1] in _COUNT_WORDS):
        return False
    return any(
        word in _SENSITIVE_WORDS
        or (word not in _PLURAL_EXCEPTIONS and word.endswith("s") and word[:-1] in _SENSITIVE_WORDS)
        for word in words
    )


def redact(data: Mapping[str, object]) -> dict[str, object]:
    """Return a copy of ``data`` with the values of credential fields replaced by REDACTED.

    Nested mappings and lists are redacted too. ``data`` itself is not changed.
    """
    return {
        name: REDACTED if _is_sensitive(name) else _redact_value(value)
        for name, value in data.items()
    }


def _redact_value(value: object) -> object:
    if isinstance(value, Mapping):
        return redact(cast(Mapping[str, object], value))
    if isinstance(value, list | tuple):
        return [_redact_value(item) for item in cast(Sequence[object], value)]
    return value
