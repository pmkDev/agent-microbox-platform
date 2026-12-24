"""The run interface's version and its refusals (``docs/run-interface.md``, ADR-0015).

Every operation's path starts with the version (``/v1/runs``). A path that names another
version, or none, is refused with the versions this service speaks, so a caller built for
another version learns why instead of getting an answer it misreads.
"""

import re
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import cast

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

#: The version of the run interface this service speaks: the first segment of every path.
VERSION = "v1"

#: What looks like a version, known or not: v2, V1, v1.1, v1beta.
_VERSION_SEGMENT = re.compile(r"[vV][0-9].*")


class ErrorCode(Enum):
    """Every refusal of the run interface: the ``code`` in the answer and its HTTP status.

    A caller tells refusals apart by the code, so one never changes within a version.
    """

    UNKNOWN_VERSION = ("unknown_version", 404)
    UNKNOWN_OPERATION = ("unknown_operation", 404)
    METHOD_NOT_ALLOWED = ("method_not_allowed", 405)
    SERVICE_ERROR = ("service_error", 500)
    INVALID_JSON = ("invalid_json", 400)
    BODY_TOO_LARGE = ("body_too_large", 413)
    INVALID_REQUEST = ("invalid_request", 422)
    PLATFORM_KILLED = ("platform_killed", 503)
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
