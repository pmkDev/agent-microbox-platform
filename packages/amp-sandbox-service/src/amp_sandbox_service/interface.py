"""The run interface's version, its callers and its refusals (``docs/run-interface.md``,
ADR-0015).

Every operation's path starts with the version (``/v1/runs``). A path that names another
version, or none, is refused with the versions this service speaks, so a caller built for
another version learns why instead of getting an answer it misreads.

There is no login, and a browser on the same machine reaches a loopback port too. So
:class:`ProgramsOnly` refuses, before anything else looks at a request, what only a browser
sends for a web page, and what only a browser can be tricked into.
"""

import re
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import cast

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

#: The version of the run interface this service speaks: the first segment of every path.
VERSION = "v1"

#: What looks like a version, known or not: v2, V1, v1.1, v1beta.
_VERSION_SEGMENT = re.compile(r"[vV][0-9].*")

#: The names a program reaches the service by, all documented in docs/run-interface.md: this
#: machine's loopback (a port-forward) and the Service's names in the cluster. A web page
#: whose own name was pointed at this machine (DNS rebinding) comes with that name.
HOSTS = frozenset(
    {
        "127.0.0.1",
        "localhost",
        "[::1]",
        "amp-sandbox-service",
        "amp-sandbox-service.amp",
        "amp-sandbox-service.amp.svc",
        "amp-sandbox-service.amp.svc.cluster.local",
    }
)
#: A Host header: a name or an address, and any port (a port-forward may choose its own).
_HOST = re.compile(r"(\[[^\]]*\]|[^:]*)(?::[0-9]+)?")


class ErrorCode(Enum):
    """Every refusal of the run interface: the ``code`` in the answer and its HTTP status.

    A caller tells refusals apart by the code, so one never changes within a version.
    """

    FROM_WEB_PAGE = ("from_web_page", 403)
    UNKNOWN_HOST = ("unknown_host", 403)
    WRONG_CONTENT_TYPE = ("wrong_content_type", 415)
    UNKNOWN_VERSION = ("unknown_version", 404)
    UNKNOWN_OPERATION = ("unknown_operation", 404)
    METHOD_NOT_ALLOWED = ("method_not_allowed", 405)
    SERVICE_ERROR = ("service_error", 500)
    INVALID_JSON = ("invalid_json", 400)
    BODY_TOO_LARGE = ("body_too_large", 413)
    INVALID_REQUEST = ("invalid_request", 422)
    PLATFORM_KILLED = ("platform_killed", 503)
    REPOSITORY_TOO_LARGE = ("repository_too_large", 413)
    INVALID_REPOSITORY = ("invalid_repository", 422)
    UNKNOWN_REPOSITORY = ("unknown_repository", 404)
    UNKNOWN_RUN = ("unknown_run", 404)
    UNKNOWN_OUTPUT = ("unknown_output", 404)

    def __init__(self, code: str, http_status: int) -> None:
        self.code = code
        self.http_status = http_status


class RefusedError(Exception):
    """A request the service refuses; raised by an operation, answered as JSON."""

    def __init__(self, reason: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _answer(reason: ErrorCode, message: str, **more: object) -> JSONResponse:
    return JSONResponse(
        {"error": message, "code": reason.code, **more}, status_code=reason.http_status
    )


class ProgramsOnly:
    """Refuses requests a web page could have caused; the rest goes on to the service."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            refusal = _not_from_a_program(str(scope["method"]), Headers(scope=scope))
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        await self._app(scope, receive, send)


def _not_from_a_program(method: str, headers: Headers) -> JSONResponse | None:
    """The refusal of a request with these headers, or None when a program sent it."""
    # Sec-Fetch-Site is "none" when the user typed the address: no page is involved.
    if "origin" in headers or headers.get("sec-fetch-site", "none") != "none":
        return _answer(
            ErrorCode.FROM_WEB_PAGE,
            "the request comes from a web page: only programs may use this service",
        )
    hosts = headers.getlist("host")
    host = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
    if host is None or host.group(1).lower() not in HOSTS:
        return _answer(
            ErrorCode.UNKNOWN_HOST,
            "the service does not go by this host name: use 127.0.0.1 or localhost",
        )
    has_body = "transfer-encoding" in headers or headers.get("content-length", "0") != "0"
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if method == "POST" and has_body and media_type != "application/json":
        return _answer(
            ErrorCode.WRONG_CONTENT_TYPE, "a body needs the header Content-Type: application/json"
        )
    return None


async def _refused(_: Request, error: Exception) -> JSONResponse:
    return _answer(cast(RefusedError, error).reason, str(error))


async def _no_such_path(request: Request, _: Exception) -> JSONResponse:
    version = request.url.path.lstrip("/").split("/", 1)[0]
    if version == VERSION:
        return _answer(ErrorCode.UNKNOWN_OPERATION, f"version {VERSION} has no such operation")
    problem = (
        f"unknown interface version {version!r}"
        if _VERSION_SEGMENT.fullmatch(version)
        else "the path names no interface version"
    )
    return _answer(
        ErrorCode.UNKNOWN_VERSION,
        f"{problem}: this service speaks {VERSION} (for example /{VERSION}/runs)",
        versions=[VERSION],
    )


async def _wrong_method(_: Request, error: Exception) -> JSONResponse:
    answer = _answer(
        ErrorCode.METHOD_NOT_ALLOWED, "this operation has another method: see the header Allow"
    )
    if isinstance(error, HTTPException):
        answer.headers.update(error.headers or {})
    return answer


async def _fault(_: Request, __: Exception) -> JSONResponse:
    # The fault itself goes to the log (Starlette raises it again after this answer).
    return _answer(ErrorCode.SERVICE_ERROR, "the sandbox service failed: see its log")


#: The application's exception handlers: every refusal and fault has a documented answer.
EXCEPTION_HANDLERS: dict[
    int | type[Exception], Callable[[Request, Exception], Awaitable[JSONResponse]]
] = {
    RefusedError: _refused,
    404: _no_such_path,
    405: _wrong_method,
    Exception: _fault,
}
