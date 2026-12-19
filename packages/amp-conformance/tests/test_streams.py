"""The stream checks: a well-formed event sequence reassembles, a malformed one fails."""

from typing import Any

import pytest
from amp_conformance import ServerSentEvent, StreamError, assemble_stream, parse_sse

START: dict[str, Any] = {
    "type": "message_start",
    "message": {
        "id": "msg_x",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 4, "output_tokens": 1},
    },
}


def ev(data: dict[str, Any]) -> ServerSentEvent:
    return ServerSentEvent(event=data["type"], data=data)


def text_block(index: int, *pieces: str) -> list[ServerSentEvent]:
    start = {
        "type": "content_block_start",
        "index": index,
        "content_block": {"type": "text", "text": ""},
    }
    deltas = [
        {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": p}}
        for p in pieces
    ]
    return [ev(start), *(ev(d) for d in deltas), ev({"type": "content_block_stop", "index": index})]


def tool_block(index: int, *pieces: str) -> list[ServerSentEvent]:
    block: dict[str, Any] = {"type": "tool_use", "id": "toolu_x", "name": "lookup", "input": {}}
    start: dict[str, Any] = {"type": "content_block_start", "index": index, "content_block": block}
    deltas = [
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": p},
        }
        for p in pieces
    ]
    return [ev(start), *(ev(d) for d in deltas), ev({"type": "content_block_stop", "index": index})]


def end(stop_reason: str = "end_turn") -> list[ServerSentEvent]:
    return [
        ev(
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 9},
            }
        ),
        ev({"type": "message_stop"}),
    ]


PING = ev({"type": "ping"})


def test_a_well_formed_stream_reassembles_into_the_final_message() -> None:
    events = [
        ev(START),
        PING,
        *text_block(0, "Hel", "lo"),
        PING,
        *tool_block(1, '{"q": ', '"box"}'),
        *end("tool_use"),
    ]

    message = assemble_stream(events)

    assert message["content"] == [
        {"type": "text", "text": "Hello"},
        {"type": "tool_use", "id": "toolu_x", "name": "lookup", "input": {"q": "box"}},
    ]
    assert message["stop_reason"] == "tool_use"
    assert message["usage"] == {"input_tokens": 4, "output_tokens": 9}


def test_a_tool_call_without_input_deltas_has_empty_input() -> None:
    message = assemble_stream([ev(START), *tool_block(0), *end("tool_use")])

    assert message["content"][0]["input"] == {}


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([*text_block(0, "Hi"), *end()], id="no-message-start"),
        pytest.param([ev(START), *text_block(0, "Hi"), end()[0]], id="no-message-stop"),
        pytest.param([ev(START), *text_block(0, "Hi"), end()[1]], id="no-message-delta"),
        pytest.param([ev(START), *text_block(1, "Hi"), *end()], id="index-skips-a-block"),
        pytest.param([ev(START), *text_block(0, "Hi")[:2], *end()], id="block-never-stops"),
        pytest.param(
            [ev(START), *text_block(0, "Hi"), *end(), PING], id="event-after-message-stop"
        ),
        pytest.param([ev(START), ev(START), *text_block(0, "Hi"), *end()], id="two-starts"),
        pytest.param([ev(START), *tool_block(0, '{"q": '), *end()], id="tool-json-incomplete"),
        pytest.param(
            [
                ev(START),
                *text_block(0)[:1],
                ev(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": "{}"},
                    }
                ),
                *text_block(0)[1:],
                *end(),
            ],
            id="delta-type-does-not-match-block",
        ),
        pytest.param(
            [
                ev(START),
                ServerSentEvent(event="ping", data={"type": "message_stop"}),
            ],
            id="event-name-disagrees-with-data",
        ),
        pytest.param(
            [
                ev(START),
                ev({"type": "error", "error": {"type": "overloaded_error", "message": "x"}}),
            ],
            id="error-event",
        ),
    ],
)
def test_a_malformed_stream_is_rejected(events: list[ServerSentEvent]) -> None:
    with pytest.raises(StreamError):
        assemble_stream(events)


def test_sse_text_parses_into_events() -> None:
    text = (
        ": a comment\r\n"
        "event: ping\r\n"
        'data: {"type": "ping"}\r\n'
        "\r\n"
        "event: message_stop\n"
        'data: {"type":\n'
        'data: "message_stop"}\n'
        "\n"
    )

    assert parse_sse(text) == [
        ServerSentEvent(event="ping", data={"type": "ping"}),
        ServerSentEvent(event="message_stop", data={"type": "message_stop"}),
    ]
