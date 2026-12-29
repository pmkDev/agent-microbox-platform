"""The mock model's ASGI application."""

import base64
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from amp_mock_model._json import as_list, as_object
from amp_mock_model.fixtures import (
    Fixture,
    ScriptedError,
    default_fixtures,
    fingerprint,
    match_pseudonymized,
)
from amp_mock_model.tokens import count_input_tokens, count_output_tokens

DEFAULT_TEXT = "This is the mock model's default reply."
#: A last user message that starts with this is echoed (see :func:`echo_reply`).
ECHO_PREFIX = "Echo: "

# Characters per input_json_delta when a tool call streams.
_JSON_CHUNK = 10
_WORDS = re.compile(r"\S+\s*|\s+")

#: The content blocks of a reply, computed from the request body.
Reply = Callable[[dict[str, Any]], list[dict[str, Any]]]
#: Cuts a block's text or tool-call JSON into the pieces of its deltas.
Split = Callable[[str], list[str]]


def _by_word(text: str) -> list[str]:
    """One delta per word, with the whitespace that follows it."""
    return _WORDS.findall(text)


def _by_ten(encoded: str) -> list[str]:
    """One delta per ten characters."""
    return [encoded[i : i + _JSON_CHUNK] for i in range(0, len(encoded), _JSON_CHUNK)]


def _error(error: ScriptedError, request_id: str) -> JSONResponse:
    headers = {"request-id": request_id}
    if error.retry_after is not None:
        headers["retry-after"] = str(error.retry_after)
    body = {
        "type": "error",
        "error": {"type": error.type, "message": error.message},
        "request_id": request_id,
    }
    return JSONResponse(body, status_code=error.status, headers=headers)


def _invalid(message: str, request_id: str) -> JSONResponse:
    return _error(ScriptedError(400, "invalid_request_error", message), request_id)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:24]


def _validate(body: dict[str, Any], *, needs_max_tokens: bool) -> str | None:
    """The message of the invalid_request_error for ``body``, or None when it is valid."""
    model = body.get("model")
    if not isinstance(model, str) or not model:
        return "model: Field required"
    if needs_max_tokens:
        max_tokens = body.get("max_tokens")
        if max_tokens is None:
            return "max_tokens: Field required"
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
            return "max_tokens: Input should be a positive integer"
    if "messages" not in body:
        return "messages: Field required"
    messages = as_list(body.get("messages"))
    if not messages:
        return "messages: at least one message is required"
    for index, item in enumerate(messages):
        message = as_object(item) or {}
        # A system message after the first one: what Claude Code sends since 2.1.358.
        roles = ("user", "assistant") if index == 0 else ("user", "assistant", "system")
        if message.get("role") not in roles:
            return f"messages.{index}.role: Input should be 'user' or 'assistant'"
        if not isinstance(message.get("content"), str | list):
            return f"messages.{index}.content: Field required"
    if "stream" in body and not isinstance(body["stream"], bool):
        return "stream: Input should be a valid boolean"
    if _global_after_narrower(body):
        return (
            '`cache_control.scope: "global"` is only valid when every preceding block is also'
            " globally scoped."
        )
    return None


def _global_after_narrower(body: dict[str, Any]) -> bool:
    """Whether a system block is cached globally after content that is not, tools included.

    Anthropic refused Claude Code's calls through AMP for this (#226).
    """
    narrower = bool(as_list(body.get("tools")))
    for item in as_list(body.get("system")):
        cache = as_object((as_object(item) or {}).get("cache_control")) or {}
        if cache.get("scope") != "global":
            narrower = True
        elif narrower:
            return True
    return False


def _last_user_content(body: dict[str, Any]) -> Any:
    for item in reversed(as_list(body.get("messages"))):
        message = as_object(item) or {}
        if message.get("role") == "user":
            return message.get("content")
    return ""


def _text_of(content: Any) -> str:
    """The text of a message's content: the string, or its text blocks joined."""
    if isinstance(content, str):
        return content
    blocks = (as_object(item) or {} for item in as_list(content))
    return "".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")


def echo_reply(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Echo a last user message that starts with :data:`ECHO_PREFIX`; else the default reply.

    The echo is the text after the prefix, then a line ``Received (base64): <text>``. A hop
    that re-identifies pseudonyms in the answer changes the first copy but cannot change
    the encoded one, so a caller behind it reads exactly what the model received. This is
    scenario (c), the PII round trip, against the mock model.
    """
    text = _text_of(_last_user_content(body))
    if not text.startswith(ECHO_PREFIX):
        return [{"type": "text", "text": DEFAULT_TEXT}]
    echoed = text.removeprefix(ECHO_PREFIX)
    encoded = base64.b64encode(echoed.encode()).decode("ascii")
    return [{"type": "text", "text": f"{echoed}\nReceived (base64): {encoded}"}]


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def _stream_events(
    message: dict[str, Any], split_text: Split = _by_word, split_json: Split = _by_ten
) -> list[bytes]:
    """The SSE events of ``message``, in the documented order."""
    start_message: dict[str, Any] = {
        **message,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {**message["usage"], "output_tokens": 1},
    }
    events = [
        _sse("message_start", {"type": "message_start", "message": start_message}),
        _sse("ping", {"type": "ping"}),
    ]
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            start_block: dict[str, Any] = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": piece} for piece in split_text(block["text"])]
        elif block["type"] == "tool_use":
            start_block = {**block, "input": {}}
            encoded = json.dumps(block["input"])
            deltas = [
                {"type": "input_json_delta", "partial_json": piece} for piece in split_json(encoded)
            ]
        else:
            raise ValueError(f"the mock model cannot stream a {block['type']!r} block")
        events.append(
            _sse(
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": start_block},
            )
        )
        events.extend(
            _sse("content_block_delta", {"type": "content_block_delta", "index": index, "delta": d})
            for d in deltas
        )
        events.append(_sse("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": message["stop_reason"],
                    "stop_sequence": message["stop_sequence"],
                },
                "usage": {"output_tokens": message["usage"]["output_tokens"]},
            },
        )
    )
    events.append(_sse("message_stop", {"type": "message_stop"}))
    return events


def create_app(
    fixtures: Sequence[Fixture] | None = None,
    *,
    default_text: str = DEFAULT_TEXT,
    api_key: str | None = None,
    reply: Reply | None = None,
    split_text: Split = _by_word,
    split_json: Split = _by_ten,
) -> Starlette:
    """The mock model as an ASGI app.

    ``fixtures`` replaces the packaged script. Without a matching fixture the reply is
    ``reply(request body)`` when given, else ``default_text``. With ``api_key`` set, a
    request must present it in ``x-api-key`` or as a bearer token, or it gets a 401
    ``authentication_error``. A streamed reply cuts text with ``split_text`` (by default
    one delta per word) and tool-call JSON with ``split_json`` (ten characters each).
    """
    scripted = list(default_fixtures() if fixtures is None else fixtures)
    script = {fingerprint(f.when): f for f in scripted}

    async def parse(request: Request, request_id: str) -> dict[str, Any] | Response:
        if api_key is not None:
            presented = request.headers.get("x-api-key")
            bearer = request.headers.get("authorization")
            if presented != api_key and bearer != f"Bearer {api_key}":
                error = ScriptedError(401, "authentication_error", "invalid x-api-key")
                return _error(error, request_id)
        if not request.headers.get("anthropic-version"):
            return _invalid("anthropic-version: header is required", request_id)
        try:
            body = as_object(json.loads(await request.body()))
        except ValueError:
            body = None
        if body is None:
            return _invalid("There was an error parsing the body of your request", request_id)
        return body

    async def messages(request: Request) -> Response:
        request_id = "req_mock_" + _digest(await request.body())
        body = await parse(request, request_id)
        if isinstance(body, Response):
            return body
        problem = _validate(body, needs_max_tokens=True)
        if problem is not None:
            return _invalid(problem, request_id)
        last = _last_user_content(body)
        fixture = script.get(fingerprint(last)) or match_pseudonymized(last, scripted)
        if fixture is not None and fixture.error is not None:
            return _error(fixture.error, request_id)
        if fixture is not None and fixture.content is not None:
            content = fixture.content
        elif reply is not None:
            content = reply(body)
        else:
            content = [{"type": "text", "text": default_text}]
        uses_tool = any(block.get("type") == "tool_use" for block in content)
        message: dict[str, Any] = {
            "id": "msg_mock_" + request_id.removeprefix("req_mock_"),
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": content,
            "stop_reason": "tool_use" if uses_tool else "end_turn",
            "stop_sequence": None,
            "usage": {
                "input_tokens": count_input_tokens(body),
                "output_tokens": count_output_tokens(content),
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        }
        headers = {"request-id": request_id}
        if not body.get("stream", False):
            return JSONResponse(message, headers=headers)

        async def stream() -> AsyncIterator[bytes]:
            for event in _stream_events(message, split_text, split_json):
                yield event

        headers["cache-control"] = "no-cache"
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

    async def count_tokens(request: Request) -> Response:
        request_id = "req_mock_" + _digest(await request.body())
        body = await parse(request, request_id)
        if isinstance(body, Response):
            return body
        problem = _validate(body, needs_max_tokens=False)
        if problem is not None:
            return _invalid(problem, request_id)
        return JSONResponse(
            {"input_tokens": count_input_tokens(body)}, headers={"request-id": request_id}
        )

    async def http_error(request: Request, exc: Exception) -> Response:
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        kinds = {404: "not_found_error", 405: "invalid_request_error"}
        error = ScriptedError(status, kinds.get(status, "api_error"), f"{request.url.path}: {exc}")
        return _error(error, "req_mock_" + _digest(request.url.path.encode()))

    return Starlette(
        routes=[
            Route("/v1/messages", messages, methods=["POST"]),
            Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
        ],
        exception_handlers={HTTPException: http_error},
    )
