"""The suite against a real model, such as Ollama: the same requests, compared by shape.

A real model words its answers differently from one call to the next, and through the PII
service it reads pseudonyms where the direct call reads names. So the chain and the
direct call must agree on everything but the words: the status, whether it streamed, the
stop reason, which tools were called and with complete input, that an answer came back
as text, and that output tokens were counted.

The cases are the core suite's non-streaming and streaming cases with the model's name,
room for a reasoning model to think first, and temperature 0. The scripted error cases
and ``count_tokens`` belong to the mock model; a hop's own tests cover how the chain
answers ``count_tokens`` for an upstream without it.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, ClassVar

from amp_mock_model import create_app
from amp_mock_model.server import ASGIApp

from amp_conformance.cases import BOOKING_TOOL, CORE_CASES, WEATHER_TOOL, Case
from amp_conformance.check import Exchange
from amp_conformance.suite import ConformanceSuite

#: The core cases a real model can answer: everything but scripted errors and count_tokens.
REAL_MODEL_CASES = (
    "plain-text",
    "multi-turn",
    "system-prompt",
    "tool-use-round-trip",
    "streaming-text",
    "streaming-tool-use",
)
#: Room for a reasoning model's thinking before the answer, which counts against it.
REAL_MODEL_MAX_TOKENS = 4096
_THINKING = frozenset({"thinking", "redacted_thinking"})
_REQUIRED_INPUT: dict[str, tuple[str, ...]] = {
    tool["name"]: tuple(tool["input_schema"]["required"]) for tool in (WEATHER_TOOL, BOOKING_TOOL)
}


def real_model_cases(model: str, *, max_tokens: int = REAL_MODEL_MAX_TOKENS) -> tuple[Case, ...]:
    """:data:`REAL_MODEL_CASES` for ``model``, at temperature 0."""
    by_name = {case.name: case for case in CORE_CASES}
    return tuple(
        replace(
            by_name[name],
            body={**by_name[name].body, "model": model, "max_tokens": max_tokens, "temperature": 0},
        )
        for name in REAL_MODEL_CASES
    )


def _complete(call: dict[str, Any]) -> bool:
    required = _REQUIRED_INPUT.get(str(call.get("name")), ())
    tool_input = call.get("input")
    return (
        isinstance(call.get("id"), str)
        and bool(call.get("id"))
        and isinstance(tool_input, dict)
        and all(key in tool_input for key in required)
    )


def normalize_by_shape(exchange: Exchange) -> dict[str, Any]:
    """What a hop chain in front of a real model must preserve: everything but the words.

    Thinking blocks are left out: whether a model shows its reasoning, and how long it is,
    varies between calls. Text is required only for an answer that ended its turn; before
    a tool call a model may or may not say something.
    """
    body = exchange.body
    if exchange.status != 200:
        return {
            "status": exchange.status,
            "type": body.get("type"),
            "error": body.get("error", {}).get("type"),
        }
    blocks: list[dict[str, Any]] = [
        block for block in body.get("content", []) if block.get("type") not in _THINKING
    ]
    calls = [block for block in blocks if block.get("type") == "tool_use"]
    texts = [str(block.get("text", "")) for block in blocks if block.get("type") == "text"]
    stop_reason = body.get("stop_reason")
    output_tokens = body.get("usage", {}).get("output_tokens")
    return {
        "status": 200,
        "streamed": exchange.streamed,
        "type": body.get("type"),
        "role": body.get("role"),
        "stop_reason": stop_reason,
        "block_types": sorted({str(block.get("type")) for block in blocks} - {"text"}),
        "tools_called": sorted({str(call.get("name")) for call in calls}),
        "tool_calls_complete": all(_complete(call) for call in calls),
        "answered_in_text": any(text.strip() for text in texts)
        if stop_reason == "end_turn"
        else None,
        "output_tokens_counted": isinstance(output_tokens, int) and output_tokens > 0,
    }


class RealModelSuite(ConformanceSuite):
    """The suite for a chain in front of a real model; subclasses set ``cases``::

    class TestOllama(RealModelSuite):
        cases = real_model_cases("gpt-oss:20b")
    """

    cases: ClassVar[tuple[Case, ...]] = ()

    def normalize(self, exchange: Exchange) -> dict[str, Any]:
        return normalize_by_shape(exchange)


Send = Callable[[Any], Awaitable[None]]


def ollama_like(model: str) -> ASGIApp:
    """A fake Ollama for T1: the mock model behind Ollama's quirks.

    Like Ollama's Anthropic-compatible API it accepts any credential or none, serves
    ``POST /v1/messages`` and answers every other path, ``count_tokens`` included, with a
    plain-text ``404 page not found``, and answers a model it does not have with a
    ``404 not_found_error``. ``GET /api/tags`` lists ``model``, as Ollama lists its models.
    """
    mock = create_app()

    async def plain_404(send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"404 page not found"})

    async def app(scope: Any, receive: Any, send: Send) -> None:
        if scope["type"] != "http":
            await mock(scope, receive, send)
            return
        if scope["path"] == "/api/tags" and scope["method"] == "GET":
            listed = {"models": [{"name": model, "model": model, "digest": "0" * 64}]}
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": json.dumps(listed).encode()})
            return
        if scope["path"] != "/v1/messages" or scope["method"] != "POST":
            await plain_404(send)
            return
        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        try:
            requested = json.loads(body).get("model")
        except (ValueError, AttributeError):
            requested = None
        if requested != model:
            error = {
                "type": "error",
                "error": {"type": "not_found_error", "message": f"model '{requested}' not found"},
            }
            await send(
                {
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": json.dumps(error).encode()})
            return
        replayed = False

        async def replay() -> Any:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        # The mock wants the header the Anthropic API requires; Ollama does not.
        headers = [(k, v) for k, v in scope["headers"] if k != b"anthropic-version"]
        headers.append((b"anthropic-version", b"2023-06-01"))
        await mock({**scope, "headers": headers}, replay, send)

    return app
