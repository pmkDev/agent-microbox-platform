"""Non-streaming POST /v1/messages: scripted replies in the Messages API wire format."""

from typing import Any

import httpx
from amp_mock_model import Fixture, create_app, serve

MODEL = "claude-haiku-5-5"
WEATHER_TOOL: dict[str, Any] = {
    "name": "get_weather",
    "description": "Current weather for a city.",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def ask(content: Any, **extra: Any) -> dict[str, Any]:
    return {
        "model": MODEL,
        "max_tokens": 256,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def test_a_scripted_prompt_gets_its_scripted_text_reply(client: httpx.Client) -> None:
    response = client.post("/v1/messages", json=ask("Say hello."))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["request-id"].startswith("req_")
    body = response.json()
    assert body["id"].startswith("msg_")
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert body["model"] == MODEL
    assert body["content"] == [{"type": "text", "text": "Hello from the mock model."}]
    assert body["stop_reason"] == "end_turn"
    assert body["stop_sequence"] is None
    # "Say hello." is 3 tokens; "Hello from the mock model." is 6.
    assert body["usage"]["input_tokens"] == 3
    assert body["usage"]["output_tokens"] == 6


def test_the_same_request_gets_the_same_response(client: httpx.Client) -> None:
    first = client.post("/v1/messages", json=ask("Say hello."))
    second = client.post("/v1/messages", json=ask("Say hello."))

    assert first.json() == second.json()
    assert first.headers["request-id"] == second.headers["request-id"]


def test_an_unscripted_prompt_gets_the_default_reply(client: httpx.Client) -> None:
    body = client.post("/v1/messages", json=ask("Nothing scripts this prompt.")).json()

    assert body["content"] == [{"type": "text", "text": "This is the mock model's default reply."}]
    assert body["stop_reason"] == "end_turn"


def test_the_reply_follows_the_last_user_message_only(client: httpx.Client) -> None:
    request = {
        "model": MODEL,
        "max_tokens": 256,
        "messages": [
            {"role": "user", "content": "Nothing scripts this prompt."},
            {"role": "assistant", "content": "This is the mock model's default reply."},
            {"role": "user", "content": [{"type": "text", "text": "Say hello."}]},
        ],
    }

    body = client.post("/v1/messages", json=request).json()

    assert body["content"] == [{"type": "text", "text": "Hello from the mock model."}]


def test_a_tool_prompt_gets_a_tool_use_block(client: httpx.Client) -> None:
    request = ask("What is the weather in Testville?", tools=[WEATHER_TOOL])

    body = client.post("/v1/messages", json=request).json()

    assert body["stop_reason"] == "tool_use"
    assert body["content"] == [
        {"type": "text", "text": "Let me check the weather."},
        {
            "type": "tool_use",
            "id": "toolu_mock_weather_0001",
            "name": "get_weather",
            "input": {"city": "Testville"},
        },
    ]


def test_a_tool_result_gets_the_scripted_answer_in_either_content_form(
    client: httpx.Client,
) -> None:
    def follow_up(result_content: Any) -> dict[str, Any]:
        return {
            "model": MODEL,
            "max_tokens": 256,
            "tools": [WEATHER_TOOL],
            "messages": [
                {"role": "user", "content": "What is the weather in Testville?"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_mock_weather_0001",
                            "name": "get_weather",
                            "input": {"city": "Testville"},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_mock_weather_0001",
                            "content": result_content,
                        }
                    ],
                },
            ],
        }

    as_string = client.post("/v1/messages", json=follow_up("Sunny, 21 degrees")).json()
    as_blocks = client.post(
        "/v1/messages", json=follow_up([{"type": "text", "text": "Sunny, 21 degrees"}])
    ).json()

    expected = [{"type": "text", "text": "It is sunny and 21 degrees in Testville."}]
    assert as_string["content"] == expected
    assert as_blocks["content"] == expected
    assert as_string["stop_reason"] == "end_turn"


def test_custom_fixtures_replace_the_default_script() -> None:
    app = create_app(
        fixtures=[Fixture(when="Ping?", content=[{"type": "text", "text": "Pong."}])],
        default_text="Unscripted.",
    )
    with (
        serve(app) as url,
        httpx.Client(base_url=url, headers={"anthropic-version": "2023-06-01"}) as custom,
    ):
        scripted = custom.post("/v1/messages", json=ask("Ping?")).json()
        unscripted = custom.post("/v1/messages", json=ask("Say hello.")).json()

    assert scripted["content"] == [{"type": "text", "text": "Pong."}]
    assert unscripted["content"] == [{"type": "text", "text": "Unscripted."}]
