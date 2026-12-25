"""What a run's model traffic says: the run log's entries for a request and its answer.

One Messages API call becomes entries (``docs/run-interface.md``, The run log), in the
order in which they passed the PII service: what the agent told the model, then what the
model answered.

- A **tool call** and a **model message** come only from the model's answer, never from a
  request. An agent that writes a tool call into the history it sends, or prints one, does
  not get it into the log as a call of the model's.
- A request repeats the whole conversation so far. Every item has a **fingerprint** of what
  it says, by which the recorder (:mod:`amp_pii_service.run_log`) tells what is new.
- What an assistant turn of a request says and the model never sent becomes an
  ``altered_history`` entry: the agent told the model that it had said this.

Nothing is dropped without a trace: a block of an unknown kind is kept as its JSON, an
event of the answer that cannot be read as it came, and media, which is not text, leaves its
kind in ``omitted``.
"""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, cast

from amp_pii_service.lines import LineSplitter

Entry = dict[str, Any]


@dataclass(frozen=True)
class Item:
    """One entry, and the fingerprint of what it says."""

    entry: Entry
    fingerprint: str
    #: Of the last turn of a request, after everything the model said: new input.
    latest: bool = False


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha256(_json(parts).encode("utf-8", "surrogatepass")).hexdigest()


def _plain(block: Any) -> Any:
    """``block`` without its cache marker, which moves from request to request."""
    if not isinstance(block, dict):
        return block
    return {k: v for k, v in cast(dict[str, Any], block).items() if k != "cache_control"}


def _blocks(content: Any) -> list[Any]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return cast(list[Any], content) if isinstance(content, list) else [content]


# --- the request --------------------------------------------------------------------------


def _text_of(blocks: Iterable[Any]) -> tuple[str, list[str]]:
    """The text of input blocks, and the kinds of those that hold something else."""
    texts: list[str] = []
    omitted: list[str] = []
    for raw in blocks:
        block = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "document" or kind == "image":
            named = [block.get("title"), block.get("context")]
            source = block.get("source")
            source = cast(dict[str, Any], source) if isinstance(source, dict) else {}
            if source.get("type") == "text":
                named.append(source.get("data"))
            else:
                omitted.append(kind)
            texts += [text for text in named if isinstance(text, str)]
        elif raw is not None:
            texts.append(_json(_plain(raw)))
    return "\n".join(texts), omitted


def _input(kind: str, blocks: Iterable[Any], **more: Any) -> Item:
    text, omitted = _text_of(blocks)
    entry = {"type": kind, **more, "text": text, "omitted": omitted}
    # The media itself counts, so that another image is another entry.
    media = [_plain(block) for block in blocks] if omitted else None
    return Item(entry, _fingerprint(entry, media))


def _input_item(kind: str, block: Any) -> Item:
    if isinstance(block, dict) and cast(dict[str, Any], block).get("type") == "tool_result":
        block = cast(dict[str, Any], block)
        return _input(
            "tool_result",
            _blocks(block.get("content")),
            tool_call_id=block.get("tool_use_id"),
            is_error=block.get("is_error") is True,
        )
    return _input(kind, [block])


def request_items(body: dict[str, Any]) -> list[Item]:
    """Everything a request tells the model, in order: the system prompt, then the
    messages. An assistant turn's items carry the fingerprints the model's own have."""
    items: list[Item] = []
    if body.get("system") is not None:
        items += [_input_item("system_prompt", block) for block in _blocks(body["system"])]
    messages = body.get("messages")
    turns = cast(list[Any], messages) if isinstance(messages, list) else []
    latest = len(items)
    for turn in turns:
        message = cast(dict[str, Any], turn) if isinstance(turn, dict) else {"content": turn}
        blocks = _blocks(message.get("content"))
        if message.get("role") == "assistant":
            for block in blocks:
                said = _model_item(block)
                altered = {"type": "altered_history", "text": _json(_plain(block))}
                items.append(Item(altered, said.fingerprint))
            latest = len(items)
        else:
            kind = "system_prompt" if message.get("role") == "system" else "user_message"
            items += [_input_item(kind, block) for block in blocks]
    return [
        Item(item.entry, item.fingerprint, latest=index >= latest)
        for index, item in enumerate(items)
    ]


def conversation_fingerprint(items: Iterable[Item]) -> str:
    """Of a whole request: the same again is the same request, sent again."""
    return _fingerprint("conversation", [item.fingerprint for item in items])


# --- the answer ---------------------------------------------------------------------------


def _model_item(block: Any, *, complete: bool = True) -> Item:
    """The entry for a content block the model sent."""
    fields = cast(dict[str, Any], block) if isinstance(block, dict) else {}
    kind = fields.get("type")
    if kind == "tool_use":
        call = {"tool_call_id": fields.get("id"), "tool": fields.get("name")}
        entry = {"type": "tool_call", **call, "input": fields.get("input"), "complete": complete}
        return Item(entry, _fingerprint("tool_use", *call.values(), fields.get("input")))
    if kind == "text" and isinstance(fields.get("text"), str):
        name, text = "model_message", fields["text"]
    elif kind == "thinking" and isinstance(fields.get("thinking"), str):
        name, text = "model_thinking", fields["thinking"]
    else:
        name, text = "model_message", _json(_plain(block))
    return Item({"type": name, "text": text, "complete": complete}, _fingerprint(name, text))


def error_entry(status: int, body: Any) -> Entry:
    """The entry for a call that got an error instead of a message."""
    fields = cast(dict[str, Any], body) if isinstance(body, dict) else {}
    error = fields.get("error")
    message = cast(dict[str, Any], error).get("message") if isinstance(error, dict) else None
    text = message if isinstance(message, str) else "the answer was no Messages API error"
    return {"type": "model_error", "status": status, "text": text}


def message_items(body: dict[str, Any]) -> list[Item]:
    """The items of an answer that is one JSON message."""
    content = body.get("content")
    return [_model_item(block) for block in _blocks(content)] if content is not None else []


#: The delta types that add to a content block, and the field that holds the piece.
_PIECES = {
    "text_delta": "text",
    "input_json_delta": "partial_json",
    "thinking_delta": "thinking",
}


@dataclass
class _Block:
    start: dict[str, Any]
    pieces: list[str] = field(default_factory=lambda: [])
    #: An event that could not be read came in between: it may have held a piece.
    torn: bool = False

    def item(self, *, complete: bool) -> Item:
        joined = "".join(self.pieces)
        block = dict(self.start)
        if block.get("type") == "tool_use":
            if joined:
                try:
                    block["input"] = json.loads(joined)
                except ValueError:
                    # Cut off, or no JSON: as the agent got it.
                    block["input"] = joined
        else:
            for name in ("text", "thinking"):
                if isinstance(block.get(name), str):
                    block[name] += joined
        return _model_item(block, complete=complete and not self.torn)


class StreamedAnswer:
    """The items of a streamed answer, each one as soon as its content block is complete.

    It is fed the server-sent events as text.
    """

    def __init__(self) -> None:
        self._lines = LineSplitter()
        self._blocks: dict[object, _Block] = {}
        self._data: list[str] = []
        self.model: object = None
        self.usage: dict[str, Any] = {}

    def feed(self, text: str) -> list[Item | Entry]:
        found: list[Item | Entry] = []
        for line in self._lines.feed(text):
            if line.startswith("data:"):
                self._data.append(line.removeprefix("data:").removeprefix(" "))
            elif not line and self._data:
                payload, self._data = "\n".join(self._data), []
                try:
                    event = json.loads(payload)
                except ValueError:
                    event = None
                if isinstance(event, dict):
                    found += self._event(cast(dict[str, Any], event))
                else:
                    found.append(self._unreadable(payload))
        return found

    def _unreadable(self, payload: str) -> Item:
        """The entry for an event that is no JSON object: the agent got it all the same."""
        for block in self._blocks.values():
            block.torn = True
        entry = {"type": "model_message", "text": payload, "complete": False}
        return Item(entry, _fingerprint("unreadable", payload))

    def _event(self, event: dict[str, Any]) -> list[Item | Entry]:
        kind, index = event.get("type"), event.get("index")
        if kind == "message_start" and isinstance(event.get("message"), dict):
            message = cast(dict[str, Any], event["message"])
            self.model = message.get("model")
            self._use(message.get("usage"))
        elif kind == "message_delta":
            self._use(event.get("usage"))
        elif kind == "content_block_start" and isinstance(event.get("content_block"), dict):
            self._blocks[index] = _Block(event["content_block"])
        elif kind == "content_block_delta" and index in self._blocks:
            delta = event.get("delta")
            delta = cast(dict[str, Any], delta) if isinstance(delta, dict) else {}
            piece = delta.get(_PIECES.get(str(delta.get("type")), ""))
            if isinstance(piece, str):
                self._blocks[index].pieces.append(piece)
        elif kind == "content_block_stop" and index in self._blocks:
            return [self._blocks.pop(index).item(complete=True)]
        elif kind == "error":
            return [error_entry(200, event)]
        return []

    def _use(self, usage: object) -> None:
        if isinstance(usage, dict):
            self.usage.update(cast(dict[str, Any], usage))

    def cut_off(self) -> list[Item | Entry]:
        """What the agent got of an event and of content blocks that never ended."""
        found = self.feed("\n\n")
        blocks, self._blocks = self._blocks, {}
        return [*found, *(block.item(complete=False) for block in blocks.values())]
