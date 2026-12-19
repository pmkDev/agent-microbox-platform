"""Streaming POST /v1/messages: the documented SSE event sequence."""

import json
from typing import Any

import httpx

MODEL = "claude-haiku-5-5"
POEM = "A box inside a box,\nno key and no locks,\nit answers every call\nthe same way, after all."


def stream(client: httpx.Client, content: str, **extra: Any) -> tuple[httpx.Response, list[Any]]:
    request = {
        "model": MODEL,
        "max_tokens": 256,
        "stream": True,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }
    response = client.post("/v1/messages", json=request)
    events: list[tuple[str, dict[str, Any]]] = []
    for raw in response.text.split("\n\n"):
        if not raw.strip():
            continue
        lines = dict(line.split(": ", 1) for line in raw.split("\n"))
        data = json.loads(lines["data"])
        # The event name and the data's type always agree.
        assert lines["event"] == data["type"]
        events.append((lines["event"], data))
    return response, events


def test_streamed_text_follows_the_documented_event_sequence(client: httpx.Client) -> None:
    response, events = stream(client, "Write a short poem about boxes.")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    names = [name for name, _ in events]
    deltas = names.count("content_block_delta")
    assert deltas > 1
    assert names == [
        "message_start",
        "ping",
        "content_block_start",
        *["content_block_delta"] * deltas,
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    start = events[0][1]["message"]
    assert start["role"] == "assistant"
    assert start["content"] == []
    assert start["stop_reason"] is None
    assert start["model"] == MODEL
    assert events[2][1] == {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    }
    text = "".join(d["delta"]["text"] for n, d in events if n == "content_block_delta")
    assert text == POEM
    assert all(d["delta"]["type"] == "text_delta" for n, d in events if n == "content_block_delta")
    message_delta = events[-2][1]
    assert message_delta["delta"] == {"stop_reason": "end_turn", "stop_sequence": None}
    # The poem is 23 tokens: 19 words and 4 punctuation marks.
    assert message_delta["usage"] == {"output_tokens": 23}


def test_a_streamed_tool_call_sends_its_input_as_json_deltas(client: httpx.Client) -> None:
    _, events = stream(client, "Book a table for two at the Mock Bistro tomorrow at 19:30.")

    starts = [d for n, d in events if n == "content_block_start"]
    assert starts == [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_mock_booking_0001",
                "name": "book_table",
                "input": {},
            },
        }
    ]
    fragments = [
        d["delta"]["partial_json"]
        for n, d in events
        if n == "content_block_delta" and d["delta"]["type"] == "input_json_delta"
    ]
    assert len(fragments) > 1
    assert json.loads("".join(fragments)) == {
        "restaurant": "Mock Bistro",
        "party": {"adults": 2, "children": 0},
        "time": {"day": "tomorrow", "at": "19:30"},
        "notes": 'Window seat, "quiet" corner if possible.',
    }
    assert events[-2][1]["delta"]["stop_reason"] == "tool_use"


def test_text_and_tool_blocks_stream_with_their_own_indexes(client: httpx.Client) -> None:
    _, events = stream(client, "What is the weather in Testville?")

    blocks = [
        (d["index"], d["content_block"]["type"]) for n, d in events if n == "content_block_start"
    ]
    stops = [d["index"] for n, d in events if n == "content_block_stop"]
    assert blocks == [(0, "text"), (1, "tool_use")]
    assert stops == [0, 1]
