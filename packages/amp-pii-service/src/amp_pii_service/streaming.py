"""Re-identify a streamed answer (server-sent events), in one of two modes.

``true-streaming`` (the default) forwards the upstream's events as they arrive. Each
text or tool-use content block has a hold-back buffer: of what a delta brings, everything
is passed on at once except a suffix that could still become a pseudonym (it starts with
``[`` and is a proper prefix of :data:`~amp_pii_service.pseudonyms.PATTERN`, so it is
shorter than the longest pseudonym). The suffix waits for the next delta, and what is
left of it goes out in one more delta right before the block's ``content_block_stop``.
Complete pseudonyms the session knows are replaced by their values on the way.

- ``text_delta``: the text is matched as it is.
- ``input_json_delta``: the partial JSON is lexed across deltas. Only string values are
  matched (object keys stay as they are, as in the non-streaming path), on their decoded
  characters, so an escape sequence cannot hide or split a pseudonym. A value is inserted
  JSON-escaped, so the partial JSON stays valid whatever the value contains.

``buffered`` reads the whole stream, re-identifies the final message like a JSON answer,
and replays the events with each text or tool-use block's deltas replaced by one delta
that carries its whole re-identified content.

In both modes every other event (``message_start``, ``message_delta`` with its usage,
``ping``, ``content_block_start`` and ``_stop``, thinking and signature deltas) keeps
its place and its content; an ``error`` event's message is re-identified. Both modes give
the same final message.
"""

import json
import string
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Any, Literal, cast

from amp_pii_service.mapping import MappingStore
from amp_pii_service.pseudonymize import reidentify_response
from amp_pii_service.pseudonyms import MAX_LENGTH, PATTERN, could_become_pseudonym

StreamMode = Literal["true-streaming", "buffered"]
STREAM_MODES: tuple[StreamMode, ...] = ("true-streaming", "buffered")

#: Stands in the decoded text for a character that can never be part of a pseudonym:
#: JSON outside strings, and object keys.
_NO_MATCH = "\x00"
_JSON_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
#: Content block type -> (its delta type, the delta's field).
_DELTAS = {"text": ("text_delta", "text"), "tool_use": ("input_json_delta", "partial_json")}


@dataclass(frozen=True)
class _Event:
    raw: str
    data: dict[str, Any] | None

    @property
    def kind(self) -> object:
        return None if self.data is None else self.data.get("type")


def _parse_event(lines: list[str]) -> _Event:
    payload = "\n".join(
        value.removeprefix(" ")
        for name, _, value in (line.partition(":") for line in lines)
        if name == "data"
    )
    try:
        decoded = json.loads(payload)
    except ValueError:
        decoded = None
    data = cast(dict[str, Any], decoded) if isinstance(decoded, dict) else None
    return _Event("\n".join(lines) + "\n\n", data)


async def _events(lines: AsyncIterator[str]) -> AsyncIterator[_Event]:
    pending: list[str] = []
    async for line in lines:
        if line:
            pending.append(line)
        elif pending:
            yield _parse_event(pending)
            pending = []
    if pending:
        yield _parse_event(pending)


def _sse(data: dict[str, Any]) -> str:
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {data['type']}\ndata: {encoded}\n\n"


class _Values:
    """The session's values behind pseudonyms, looked up once per stream."""

    def __init__(self, session: str, store: MappingStore) -> None:
        self._session = session
        self._store = store
        self._known: dict[str, str | None] = {}

    async def of(self, pseudonyms: Iterable[str]) -> dict[str, str]:
        wanted = set(pseudonyms)
        missing = wanted - self._known.keys()
        if missing:
            found = await self._store.reidentify(self._session, missing)
            self._known.update({p: found.get(p) for p in missing})
        return {p: value for p in wanted if (value := self._known[p]) is not None}


class _JsonLexer:
    """Decodes the characters of string values in partial JSON, across deltas."""

    def __init__(self) -> None:
        self._containers: list[str] = []
        self._expect_key = False
        self._in_string = False
        self._in_key = False
        self.escape = ""  # an escape sequence that has not ended yet

    def feed(self, piece: str) -> tuple[list[str], list[str]]:
        """Decoded characters (or :data:`_NO_MATCH`) and the raw text of each."""
        chars: list[str] = []
        raws: list[str] = []
        for c in piece:
            if self.escape:
                self.escape += c
                if self.escape[1] == "u":
                    if len(self.escape) < 6:
                        continue
                    digits = self.escape[2:]
                    ok = all(d in string.hexdigits for d in digits)
                    decoded = chr(int(digits, 16)) if ok else _NO_MATCH
                else:
                    decoded = _JSON_ESCAPES.get(c, _NO_MATCH)
                chars.append(_NO_MATCH if self._in_key else decoded)
                raws.append(self.escape)
                self.escape = ""
                continue
            if self._in_string:
                if c == "\\":
                    self.escape = c
                    continue
                if c == '"':
                    self._in_string = False
                    chars.append(_NO_MATCH)
                else:
                    chars.append(_NO_MATCH if self._in_key else c)
                raws.append(c)
                continue
            in_object = bool(self._containers) and self._containers[-1] == "{"
            if c == '"':
                self._in_string = True
                self._in_key = in_object and self._expect_key
            elif c in "{[":
                self._containers.append(c)
                self._expect_key = c == "{"
            elif c in "}]":
                if self._containers:
                    self._containers.pop()
                self._expect_key = False
            elif c == ",":
                self._expect_key = in_object
            elif c == ":":
                self._expect_key = False
            chars.append(_NO_MATCH)
            raws.append(c)
        return chars, raws


class _Hold:
    """One content block's hold-back buffer."""

    def __init__(self, block_type: str) -> None:
        self.delta_type, self.field = _DELTAS[block_type]
        self._lexer = _JsonLexer() if block_type == "tool_use" else None
        self._chars: list[str] = []
        self._raws: list[str] = []

    async def take(self, piece: str, values: _Values) -> str:
        """What of the block so far can go out now, re-identified."""
        if self._lexer is None:
            chars, raws = list(piece), list(piece)
        else:
            chars, raws = self._lexer.feed(piece)
        self._chars += chars
        self._raws += raws
        cut = self._cut()
        ready = await self._render(self._chars[:cut], self._raws[:cut], values)
        del self._chars[:cut], self._raws[:cut]
        return ready

    async def rest(self, values: _Values) -> str:
        """Everything still held back, re-identified, at the end of the block."""
        ready = await self._render(self._chars, self._raws, values)
        if self._lexer is not None:
            ready += self._lexer.escape
        self._chars, self._raws = [], []
        return ready

    def _cut(self) -> int:
        """Where the suffix that could still become a pseudonym begins."""
        end = len(self._chars)
        for start in range(max(0, end - MAX_LENGTH + 1), end):
            if self._chars[start] == "[" and could_become_pseudonym("".join(self._chars[start:])):
                return start
        return end

    async def _render(self, chars: list[str], raws: list[str], values: _Values) -> str:
        matches = list(PATTERN.finditer("".join(chars)))
        if not matches:
            return "".join(raws)
        known = await values.of(match.group(0) for match in matches)
        pieces: list[str] = []
        position = 0
        for match in matches:
            value = known.get(match.group(0))
            if value is None:
                continue
            pieces.extend(raws[position : match.start()])
            pieces.append(
                value if self._lexer is None else json.dumps(value, ensure_ascii=False)[1:-1]
            )
            position = match.end()
        pieces.extend(raws[position:])
        return "".join(pieces)


async def _reidentified_error(event: _Event, session: str, store: MappingStore) -> str:
    if event.data is None:
        return event.raw
    rewritten = await reidentify_response(event.data, session, store)
    return event.raw if rewritten == event.data else _sse(rewritten)


async def _true_streaming(
    events: AsyncIterator[_Event], session: str, store: MappingStore
) -> AsyncIterator[str]:
    values = _Values(session, store)
    holds: dict[object, _Hold] = {}
    async for event in events:
        data = event.data
        if data is None:
            yield event.raw
            continue
        index = data.get("index")
        if event.kind == "content_block_start":
            block = data.get("content_block")
            block = cast(dict[str, Any], block) if isinstance(block, dict) else {}
            if block.get("type") == "text":
                hold = holds[index] = _Hold("text")
                text = block.get("text")
                if isinstance(text, str) and text:
                    ready = await hold.take(text, values)
                    if ready != text:
                        yield _sse({**data, "content_block": {**block, "text": ready}})
                        continue
            elif block.get("type") == "tool_use":
                holds[index] = _Hold("tool_use")
                if block.get("input"):
                    rewritten = await reidentify_response({"content": [block]}, session, store)
                    if rewritten["content"][0] != block:
                        yield _sse({**data, "content_block": rewritten["content"][0]})
                        continue
        elif event.kind == "content_block_delta" and index in holds:
            hold = holds[index]
            delta = data.get("delta")
            delta = cast(dict[str, Any], delta) if isinstance(delta, dict) else {}
            piece = delta.get(hold.field)
            if delta.get("type") == hold.delta_type and isinstance(piece, str):
                ready = await hold.take(piece, values)
                if ready == piece:
                    yield event.raw
                elif ready:
                    yield _sse({**data, "delta": {**delta, hold.field: ready}})
                continue
        elif event.kind == "content_block_stop" and index in holds:
            hold = holds.pop(index)
            rest = await hold.rest(values)
            if rest:
                yield _sse(
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": hold.delta_type, hold.field: rest},
                    }
                )
        elif event.kind == "error":
            yield await _reidentified_error(event, session, store)
            continue
        yield event.raw


@dataclass
class _Block:
    start: dict[str, Any]
    pieces: list[str]


async def _buffered(
    events: AsyncIterator[_Event], session: str, store: MappingStore
) -> AsyncIterator[str]:
    received = [event async for event in events]
    blocks: dict[object, _Block] = {}
    for event in received:
        data = event.data or {}
        index = data.get("index")
        if event.kind == "content_block_start":
            block = data.get("content_block")
            if isinstance(block, dict) and cast(dict[str, Any], block).get("type") in _DELTAS:
                blocks[index] = _Block(cast(dict[str, Any], block), [])
        elif event.kind == "content_block_delta" and index in blocks:
            delta_type, field = _DELTAS[blocks[index].start["type"]]
            delta = data.get("delta")
            if isinstance(delta, dict) and cast(dict[str, Any], delta).get("type") == delta_type:
                blocks[index].pieces.append(str(cast(dict[str, Any], delta).get(field, "")))
    # The final content of each block, as the non-streaming path sees a message.
    final: dict[object, dict[str, Any]] = {}
    for index, block in list(blocks.items()):
        joined = "".join(block.pieces)
        if block.start["type"] == "text":
            final[index] = {**block.start, "text": str(block.start.get("text", "")) + joined}
        elif joined:
            try:
                final[index] = {**block.start, "input": json.loads(joined)}
            except ValueError:
                del blocks[index]  # not JSON: its deltas pass unchanged
        else:
            final[index] = block.start
    order = list(final)
    rewritten = await reidentify_response(
        {"content": [final[index] for index in order]}, session, store
    )
    content = dict(zip(order, rewritten["content"], strict=True))
    for event in received:
        data = event.data or {}
        index = data.get("index")
        if index not in blocks:
            yield (
                await _reidentified_error(event, session, store)
                if event.kind == "error"
                else event.raw
            )
            continue
        block = blocks[index]
        delta_type, field = _DELTAS[block.start["type"]]
        if event.kind == "content_block_start":
            if block.start["type"] == "text":
                yield _sse({**data, "content_block": {**block.start, "text": ""}})
            elif block.pieces:
                yield event.raw
            else:
                yield _sse({**data, "content_block": content[index]})
        elif event.kind == "content_block_delta":
            delta = data.get("delta")
            if not isinstance(delta, dict) or cast(dict[str, Any], delta).get("type") != delta_type:
                yield event.raw
        elif event.kind == "content_block_stop":
            if block.start["type"] == "text":
                whole = str(content[index]["text"])
            else:
                whole = (
                    json.dumps(content[index]["input"], ensure_ascii=False) if block.pieces else ""
                )
            if whole:
                yield _sse(
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": delta_type, field: whole},
                    }
                )
            yield event.raw
        else:
            yield event.raw


async def reidentify_stream(
    lines: AsyncIterator[str], session: str, store: MappingStore, mode: StreamMode
) -> AsyncIterator[bytes]:
    """The upstream's event stream (as lines) with the session's pseudonyms re-identified."""
    events = _events(lines)
    source = (
        _true_streaming(events, session, store)
        if mode == "true-streaming"
        else _buffered(events, session, store)
    )
    async for text in source:
        yield text.encode()
