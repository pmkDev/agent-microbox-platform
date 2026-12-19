"""Server-sent events of a streamed Messages API response: parsing and the well-formedness check."""

import json
from dataclasses import dataclass
from typing import Any, cast

from amp_conformance.errors import ConformanceError


class StreamError(ConformanceError):
    """A streamed response is not a well-formed Messages API event sequence."""


@dataclass(frozen=True)
class ServerSentEvent:
    """One SSE event: its ``event:`` name (None when absent) and its decoded ``data:``."""

    event: str | None
    data: dict[str, Any]


def parse_sse(text: str) -> list[ServerSentEvent]:
    """The events of an SSE body. Comment lines are skipped; ``data:`` lines are joined."""
    events: list[ServerSentEvent] = []
    name: str | None = None
    data: list[str] = []
    for line in [*text.replace("\r\n", "\n").split("\n"), ""]:
        if not line:
            if data:
                decoded = json.loads("\n".join(data))
                if not isinstance(decoded, dict):
                    raise StreamError(f"event data is not a JSON object: {decoded!r}")
                events.append(ServerSentEvent(event=name, data=cast(dict[str, Any], decoded)))
            name, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            name = value
        elif field == "data":
            data.append(value)
    return events


_DELTA_FIELD = {
    "text": ("text_delta", "text"),
    "tool_use": ("input_json_delta", "partial_json"),
    "thinking": ("thinking_delta", "thinking"),
}


def assemble_stream(events: list[ServerSentEvent]) -> dict[str, Any]:
    """Check the event sequence and return the final message it streams.

    The sequence is ``message_start``, then for each content block in index order a
    ``content_block_start``, its deltas and a ``content_block_stop``, then ``message_delta``
    and ``message_stop``. ``ping`` may come anywhere before ``message_stop``; unknown event
    types are ignored, as the API asks of clients. An ``error`` event fails the check.
    """
    message: dict[str, Any] | None = None
    blocks: list[dict[str, Any]] = []
    open_block: dict[str, Any] | None = None
    pieces: list[str] = []
    delta_seen = False
    stopped = False
    for position, sse in enumerate(events):
        data = sse.data
        kind = data.get("type")
        where = f"event {position} ({kind})"
        if sse.event is not None and sse.event != kind:
            raise StreamError(f"{where}: event name {sse.event!r} disagrees with its data")
        if stopped:
            raise StreamError(f"{where}: comes after message_stop")
        if kind == "ping":
            continue
        if kind == "error":
            raise StreamError(f"{where}: the stream reports an error: {data.get('error')}")
        if message is None:
            if kind != "message_start":
                raise StreamError(f"{where}: the stream must begin with message_start")
            message = dict(data["message"])
            message["usage"] = dict(message.get("usage", {}))
            if message.get("content"):
                raise StreamError(f"{where}: message_start must carry empty content")
            continue
        if kind == "message_start":
            raise StreamError(f"{where}: a second message_start")
        if kind == "content_block_start":
            if open_block is not None or delta_seen:
                raise StreamError(f"{where}: a block starts while another is open or late")
            if data.get("index") != len(blocks):
                raise StreamError(f"{where}: index {data.get('index')} is not {len(blocks)}")
            open_block = dict(data["content_block"])
            pieces = []
        elif kind == "content_block_delta":
            if open_block is None or data.get("index") != len(blocks):
                raise StreamError(f"{where}: a delta for a block that is not open")
            expected = _DELTA_FIELD.get(open_block["type"])
            delta = data["delta"]
            if delta.get("type") == "signature_delta" and open_block["type"] == "thinking":
                open_block["signature"] = delta["signature"]
            elif expected is None or delta.get("type") != expected[0]:
                raise StreamError(f"{where}: a {delta.get('type')} for a {open_block['type']}")
            else:
                pieces.append(delta[expected[1]])
        elif kind == "content_block_stop":
            if open_block is None or data.get("index") != len(blocks):
                raise StreamError(f"{where}: stops a block that is not open")
            blocks.append(_finish_block(open_block, pieces, where))
            open_block = None
        elif kind == "message_delta":
            if open_block is not None:
                raise StreamError(f"{where}: message_delta while a block is open")
            delta_seen = True
            message.update(data.get("delta", {}))
            message["usage"].update(data.get("usage", {}))
        elif kind == "message_stop":
            if not delta_seen:
                raise StreamError(f"{where}: message_stop without message_delta")
            stopped = True
    if message is None or not stopped:
        raise StreamError("the stream ended before message_stop")
    message["content"] = blocks
    return message


def _finish_block(block: dict[str, Any], pieces: list[str], where: str) -> dict[str, Any]:
    joined = "".join(pieces)
    if block["type"] == "text":
        block["text"] = block.get("text", "") + joined
    elif block["type"] == "thinking":
        block["thinking"] = block.get("thinking", "") + joined
    elif block["type"] == "tool_use" and joined:
        try:
            block["input"] = json.loads(joined)
        except ValueError as error:
            raise StreamError(f"{where}: tool input is not valid JSON: {joined!r}") from error
    return block
