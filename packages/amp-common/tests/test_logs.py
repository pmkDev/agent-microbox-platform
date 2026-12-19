"""Structured logs at the public interface of amp_common.logs: JSON lines, redacted."""

import asyncio
import contextlib
import io
import json
from typing import Any

from amp_common.logs import JsonLogger, RequestLogMiddleware
from amp_common.redaction import REDACTED

DUMMY = "dummy-secret-0000"
PLANTED = "Erika Mustermann"


def lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_an_event_is_one_json_line_with_credentials_redacted() -> None:
    stream = io.StringIO()
    JsonLogger(stream, service="test").event(
        "started", port=8080, api_key=DUMMY, upstream={"authorization": DUMMY}
    )

    [line] = lines(stream)
    assert line["event"] == "started"
    assert line["service"] == "test"
    assert line["port"] == 8080
    assert line["api_key"] == REDACTED
    assert line["upstream"] == {"authorization": REDACTED}
    assert isinstance(line["ts"], str)
    assert DUMMY not in stream.getvalue()


def test_a_value_that_is_not_json_is_logged_by_its_type_name_only() -> None:
    class Holder:
        def __repr__(self) -> str:
            return PLANTED

    stream = io.StringIO()
    JsonLogger(stream, service="test").event("odd", value=Holder())

    assert lines(stream)[0]["value"] == "<Holder>"
    assert PLANTED not in stream.getvalue()


async def _app(scope: Any, receive: Any, send: Any) -> None:
    await receive()
    scope.setdefault("state", {})["log_fields"] = {"session": "run-1", "entities": {"PERSON": 1}}
    await send({"type": "http.response.start", "status": 201, "headers": []})
    await send({"type": "http.response.body", "body": PLANTED.encode()})


async def _failing_app(scope: Any, receive: Any, send: Any) -> None:
    raise RuntimeError(f"cannot handle {PLANTED}")


def call(app: Any) -> list[dict[str, Any]]:
    stream = io.StringIO()
    middleware = RequestLogMiddleware(app, JsonLogger(stream, service="test"))
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/messages",
        "query_string": f"name={PLANTED}".encode(),
        "headers": [(b"authorization", f"Bearer {DUMMY}".encode()), (b"x-name", PLANTED.encode())],
    }
    sent: list[Any] = []

    async def receive() -> Any:
        return {"type": "http.request", "body": PLANTED.encode(), "more_body": False}

    async def send(message: Any) -> None:
        sent.append(message)

    with contextlib.suppress(RuntimeError):
        asyncio.run(middleware(scope, receive, send))
    text = stream.getvalue()
    assert PLANTED not in text
    assert DUMMY not in text
    return lines(stream)


def test_a_request_is_logged_without_headers_query_or_body() -> None:
    [line] = call(_app)

    assert line["event"] == "request"
    assert line["method"] == "POST"
    assert line["path"] == "/v1/messages"
    assert line["status"] == 201
    assert isinstance(line["latency_ms"], float)
    assert line["session"] == "run-1"
    assert line["entities"] == {"PERSON": 1}


def test_a_failing_request_is_logged_by_the_exception_type_only() -> None:
    [line] = call(_failing_app)

    assert line["event"] == "request"
    assert line["status"] == 500
    assert line["error"] == "RuntimeError"
