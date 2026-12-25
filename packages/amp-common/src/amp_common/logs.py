"""Structured logs: one JSON object per line, passed through :func:`redact` first.

:class:`JsonLogger` writes events. :class:`RequestLogMiddleware` is a plain ASGI
middleware that writes one ``request`` event per HTTP request with its method, path,
status and latency, and never its headers, query string or body. The application adds
fields of its own by setting ``scope["state"]["log_fields"]`` (in Starlette,
``request.state.log_fields``); it must put only values there that are safe to log. With
``log_only_failures`` set the same way, a request that succeeds gets no line: for what a
client polls.
Exception messages are never logged, only the exception's type: a message can quote
the input that caused it.
"""

import json
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, TextIO, cast

from amp_common.redaction import redact


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Mapping):
        return {
            str(key): _json_safe(item) for key, item in cast(Mapping[object, object], value).items()
        }
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in cast(list[object], value)]
    return f"<{type(value).__name__}>"


class JsonLogger:
    """Writes events as JSON lines to ``stream`` (stderr by default)."""

    def __init__(self, stream: TextIO | None = None, *, service: str) -> None:
        self._stream = stream if stream is not None else sys.stderr
        self._service = service
        self._lock = threading.Lock()

    def event(self, event: str, /, **fields: object) -> None:
        line = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "service": self._service,
            "event": event,
            **redact(cast(dict[str, object], _json_safe(fields))),
        }
        text = json.dumps(line, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._stream.write(text + "\n")
            self._stream.flush()


class RequestLogMiddleware:
    """Logs every HTTP request as one ``request`` event."""

    def __init__(self, app: Any, logger: JsonLogger) -> None:
        self._app = app
        self._logger = logger

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started = time.monotonic()
        status = 500
        error: str | None = None

        async def send_and_note(message: Any) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self._app(scope, receive, send_and_note)
        except BaseException as exception:
            error = type(exception).__name__
            raise
        finally:
            state = cast(dict[str, object], scope.get("state") or {})
            extra = state.get("log_fields")
            fields: dict[str, object] = {
                **(cast(dict[str, object], extra) if isinstance(extra, dict) else {}),
                "method": scope.get("method"),
                "path": scope.get("path"),
                "status": status,
                "latency_ms": round((time.monotonic() - started) * 1000, 3),
            }
            if error is not None:
                fields["error"] = error
            failed = status >= 400 or error is not None
            if failed or state.get("log_only_failures") is not True:
                self._logger.event("request", **fields)
