"""Who may call a service that has no login: programs on this machine, not a web page in its
browser.

A browser reaches a loopback port as a program does, and a page open in it can send requests
there. :class:`ProgramsOnly` refuses, before anything else looks at a request, what only a
browser sends for a web page, and what only a browser can be tricked into. It is no login:
every program that reaches the port gets through.

It is a plain ASGI middleware. The service says which host names are its own and how it
words a refusal.
"""

import re
from collections.abc import Callable
from enum import Enum
from typing import Any

#: The names a program on this machine reaches a loopback port by (a port-forward).
LOOPBACK = frozenset({"127.0.0.1", "localhost", "[::1]"})


def own_names(service: str) -> frozenset[str]:
    """The host names ``service`` goes by: loopback and its Service's names in the namespace
    ``amp``."""
    in_the_cluster = f"{service}.amp.svc"
    return LOOPBACK | {
        service,
        f"{service}.amp",
        in_the_cluster,
        f"{in_the_cluster}.cluster.local",
    }


class Refusal(Enum):
    """Why a request is not a program's: a ``code`` for callers, its HTTP status and a
    ``message`` for people.

    The rules, codes and statuses are part of version 1 of the run interface (ADR-0015),
    whose ``ErrorCode`` has a member of the same name for each.
    """

    FROM_WEB_PAGE = (
        "from_web_page",
        403,
        "the request comes from a web page: only programs may use this service",
    )
    UNKNOWN_HOST = (
        "unknown_host",
        403,
        "the service does not go by this host name: use 127.0.0.1 or localhost",
    )
    WRONG_CONTENT_TYPE = (
        "wrong_content_type",
        415,
        "a body needs the header Content-Type: application/json",
    )

    def __init__(self, code: str, http_status: int, message: str) -> None:
        self.code = code
        self.http_status = http_status
        self.message = message


#: A Host header: a name or an address, and any port (a port-forward may choose its own).
_HOST = re.compile(r"(\[[^\]]*\]|[^:]*)(?::[0-9]+)?")


def _not_from_a_program(scope: Any, hosts: frozenset[str]) -> Refusal | None:
    """Why the request or WebSocket handshake of ``scope`` is refused, or None when a
    program sent it."""
    headers: dict[str, list[str]] = {}
    for name, value in scope["headers"]:
        headers.setdefault(name.decode("latin-1"), []).append(value.decode("latin-1"))

    def first(name: str, default: str) -> str:
        return headers.get(name, [default])[0]

    # Sec-Fetch-Site is "none" when the user typed the address: no page is involved.
    if "origin" in headers or first("sec-fetch-site", "none") != "none":
        return Refusal.FROM_WEB_PAGE
    named = headers.get("host", [])
    host = _HOST.fullmatch(named[0]) if len(named) == 1 else None
    if host is None or host.group(1).lower() not in hosts:
        return Refusal.UNKNOWN_HOST
    has_body = "transfer-encoding" in headers or first("content-length", "0") != "0"
    media_type = first("content-type", "").split(";", 1)[0].strip().lower()
    # A WebSocket handshake has no method, and no body.
    if scope.get("method") == "POST" and has_body and media_type != "application/json":
        return Refusal.WRONG_CONTENT_TYPE
    return None


class ProgramsOnly:
    """Refuses requests a web page could have caused; the rest goes on to ``app``.

    ``refuse`` makes the answer to a refused HTTP request, an ASGI app. A refused WebSocket
    is closed before it is accepted.
    """

    def __init__(
        self, app: Any, *, hosts: frozenset[str], refuse: Callable[[Refusal], Any]
    ) -> None:
        self._app = app
        self._hosts = hosts
        self._refuse = refuse

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            refusal = _not_from_a_program(scope, self._hosts)
            if refusal is not None:
                if scope["type"] == "http":
                    await self._refuse(refusal)(scope, receive, send)
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self._app(scope, receive, send)
