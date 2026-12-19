"""Label values from untrusted fields, with bounded cardinality.

Destinations and secret names come from event files, which a run's guest influences (it
chooses which names to look up). Each label value is first sanitized to a strict shape and
then admitted only while its label has room: the first ``limit`` distinct values, in the order
the stored history first shows them, keep their own series, and later ones share ``(other)``.
Because the history only grows, a value never moves between its own series and ``(other)``.
"""

import ipaddress
import re

# Not hostnames or secret names, so they never collide with a real value.
OTHER = "(other)"
INVALID = "(invalid)"

_MAX_HOSTNAME = 253
_HOSTNAME = re.compile(
    r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*"
)
_SECRET_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def sanitize_destination(value: str) -> str:
    """A hostname in lower case, an IP address in canonical form, or ``(invalid)``."""
    if not value.isascii():
        return INVALID
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        # A scope ("fe80::1%eth0") is free text.
        if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
            return INVALID
        return str(address)
    host = value.lower().removesuffix(".")
    if len(host) <= _MAX_HOSTNAME and _HOSTNAME.fullmatch(host):
        return host
    return INVALID


def sanitize_secret(value: str) -> str:
    """A secret name as policies allow it (an environment variable name), or ``(invalid)``."""
    return value if _SECRET_NAME.fullmatch(value) else INVALID


class BoundedLabel:
    """Admits at most ``limit`` distinct values of one label; the rest become ``(other)``."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._admitted: set[str] = set()
        self.folded = 0

    def admit(self, value: str) -> str:
        if value in self._admitted or value == INVALID:
            return value
        if len(self._admitted) < self._limit:
            self._admitted.add(value)
            return value
        self.folded += 1
        return OTHER
