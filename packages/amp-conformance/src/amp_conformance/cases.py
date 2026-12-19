"""The core cases every hop chain must pass. They are written against the mock model's script."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from amp_conformance.errors import require

MODEL = "claude-haiku-5-5"
COUNT_TOKENS = "/v1/messages/count_tokens"

FollowUp = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class Case:
    """One conformance case: a request, or a conversation of requests, and what it must yield.

    ``follow_up`` builds the next request from the previous request and the message it got
    back, for conversations such as a tool round trip. The ``expect_*`` fields pin what the
    last turn must give, so a case never passes only because both sides failed alike.
    """

    name: str
    body: dict[str, Any]
    endpoint: str = "/v1/messages"
    follow_up: FollowUp | None = None
    expect_status: int = 200
    expect_stop_reason: str | None = None
    expect_error_type: str | None = None


WEATHER_TOOL: dict[str, Any] = {
    "name": "get_weather",
    "description": "Current weather for a city.",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}
BOOKING_TOOL: dict[str, Any] = {
    "name": "book_table",
    "description": "Book a restaurant table.",
    "input_schema": {
        "type": "object",
        "properties": {
            "restaurant": {"type": "string"},
            "party": {"type": "object"},
            "time": {"type": "object"},
            "notes": {"type": "string"},
        },
        "required": ["restaurant", "party", "time"],
    },
}


def ask(content: Any, *, max_tokens: int = 256, **extra: Any) -> dict[str, Any]:
    """A Messages API request with one user message."""
    return {
        "model": MODEL,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def answer_tool_calls(result: str) -> FollowUp:
    """A follow-up that answers every tool call of the reply with ``result``."""

    def follow_up(request: dict[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
        calls = [block for block in reply["content"] if block["type"] == "tool_use"]
        require(bool(calls), f"expected a tool call to answer, got {reply['content']!r}")
        results = [
            {"type": "tool_result", "tool_use_id": call["id"], "content": result} for call in calls
        ]
        return {
            **request,
            "messages": [
                *request["messages"],
                {"role": "assistant", "content": reply["content"]},
                {"role": "user", "content": results},
            ],
        }

    return follow_up


def _error_case(name: str, prompt: str, status: int, error_type: str, **extra: Any) -> Case:
    return Case(
        name=name,
        body=ask(prompt, **extra),
        expect_status=status,
        expect_error_type=error_type,
    )


CORE_CASES: tuple[Case, ...] = (
    Case("plain-text", ask("Say hello."), expect_stop_reason="end_turn"),
    Case(
        "multi-turn",
        {
            "model": MODEL,
            "max_tokens": 256,
            "messages": [
                {"role": "user", "content": "Put a red box left and a green box right."},
                {"role": "assistant", "content": "Done: red on the left, green on the right."},
                {"role": "user", "content": "And what colour is the second box?"},
            ],
        },
        expect_stop_reason="end_turn",
    ),
    Case(
        "system-prompt",
        ask(
            "Describe yourself in one sentence.",
            system=[{"type": "text", "text": "You are a scripted model. Answer in one sentence."}],
        ),
        expect_stop_reason="end_turn",
    ),
    Case(
        "tool-use-round-trip",
        ask("What is the weather in Testville?", tools=[WEATHER_TOOL]),
        follow_up=answer_tool_calls("Sunny, 21 degrees"),
        expect_stop_reason="end_turn",
    ),
    Case(
        "streaming-text",
        ask("Write a short poem about boxes.", stream=True),
        expect_stop_reason="end_turn",
    ),
    Case(
        "streaming-tool-use",
        ask(
            "Book a table for two at the Mock Bistro tomorrow at 19:30.",
            tools=[BOOKING_TOOL],
            stream=True,
        ),
        expect_stop_reason="tool_use",
    ),
    Case(
        "count-tokens",
        {
            "model": MODEL,
            "system": "You are a scripted model.",
            "tools": [WEATHER_TOOL],
            "messages": [{"role": "user", "content": "What is the weather in Testville?"}],
        },
        endpoint=COUNT_TOKENS,
    ),
    Case(
        "error-invalid-request",
        {"model": MODEL, "messages": [{"role": "user", "content": "Say hello."}]},
        expect_status=400,
        expect_error_type="invalid_request_error",
    ),
    _error_case(
        "error-authentication", "Trigger an authentication error.", 401, "authentication_error"
    ),
    _error_case("error-permission", "Trigger a permission error.", 403, "permission_error"),
    _error_case("error-not-found", "Trigger a not found error.", 404, "not_found_error"),
    _error_case("error-rate-limit", "Trigger a rate limit error.", 429, "rate_limit_error"),
    _error_case("error-api", "Trigger an api error.", 500, "api_error"),
    _error_case("error-overloaded", "Trigger an overloaded error.", 529, "overloaded_error"),
    _error_case(
        "error-overloaded-streaming",
        "Trigger an overloaded error.",
        529,
        "overloaded_error",
        stream=True,
    ),
)
