"""Redaction of credentials in structured data before it is logged.

Services pass request headers, configuration and log fields through
:func:`redact` before they reach a log line, a trace or an error response.
"""

from collections.abc import Mapping, Sequence
from typing import cast

REDACTED = "[REDACTED]"

# Field names, normalized to lower case with "-" as "_", whose values are credentials.
_SENSITIVE_NAMES = frozenset(
    {"authorization", "proxy_authorization", "x_api_key", "api_key", "cookie", "set_cookie"}
)
# A field named exactly like one of these, or ending in "_" plus one, is a credential.
# "input_tokens" and the like are counts, not credentials, and are kept.
_SENSITIVE_WORDS = ("token", "secret", "password")


def _is_sensitive(name: str) -> bool:
    normalized = name.lower().replace("-", "_")
    if normalized in _SENSITIVE_NAMES:
        return True
    return any(normalized == word or normalized.endswith(f"_{word}") for word in _SENSITIVE_WORDS)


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
