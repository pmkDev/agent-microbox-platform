"""The run log's source: what a run's agent and the model told each other, as it passes.

Every model call of a run goes through the PII service in every mode, and the agent cannot
write here: it reaches the service through its forwarder only, and only with Messages API
requests. So the service records each call of a run's (:class:`CallRecorder`, entries from
:mod:`amp_pii_service.conversation`), and the sandbox service collects the entries with
``POST /amp/v1/run-log`` and keeps the run log (ADR-0017). Until then they wait in a buffer
(:mod:`amp_pii_service.run_log_store`):

- What the collector has acknowledged is gone, and a run that nobody asks about is
  forgotten after an hour.
- It fails closed: a call that cannot be recorded is not made. The request is recorded
  before it goes to the model, and a content block of the answer before its end goes to
  the agent.
- What the agent got of a streamed answer is in the log, or the log has a ``gap``. An entry
  that could not be stored is stored at the end of the call. If that fails too, the call
  stays open, and the sandbox service writes the ``gap`` when the run ends.
- It has a size. A call reserves the room for what it says, and some for the answer, before
  it is made; without it, it is refused (:class:`~amp_pii_service.run_log_store.RunLogFullError`).

Entries hold the conversation in clear text, as the agent sees it: this is the user's own
log. They never hold a request's or an answer's headers, where every credential of the
platform's is, and anything in them shaped like an Anthropic key is redacted.

The other source of the log, the reports of the box's process recorder, is in
:mod:`amp_pii_service.process_records`.
"""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

import anyio
from amp_common.keys import ANTHROPIC_KEY_SHAPE
from amp_common.redaction import REDACTED

from amp_pii_service.conversation import (
    Entry,
    Item,
    StreamedAnswer,
    conversation_fingerprint,
    error_entry,
    message_items,
    request_items,
)
from amp_pii_service.run_log_store import ENTRY_OVERHEAD, Line, RunLogFullError, RunLogStore
from amp_pii_service.traces import MODEL_NAME, CallTrace, told

#: The room a call reserves for its answer, before it is made. A longer answer reserves more
#: when it comes to it.
ANSWER_BYTES = 512 * 1024
_KEY = re.compile(ANTHROPIC_KEY_SHAPE)


class CallRecorder:
    """Records one model call of a run's. :meth:`end` it, whatever happened to it."""

    def __init__(
        self,
        store: RunLogStore,
        run_id: str,
        model_call: int,
        on_end: Callable[[CallTrace], None] | None = None,
    ) -> None:
        self._store = store
        self._run_id = run_id
        self._model_call = model_call
        #: What is left of the room it has reserved.
        self._room = 0
        self._streamed = StreamedAnswer()
        self._raw = StreamedAnswer()
        #: Of a streamed answer: the agent has it or is about to get it, and it is not stored.
        self._unstored: list[Item | Entry] = []
        #: The call as the model saw it, for its trace: ``on_end`` gets it.
        self._trace = CallTrace()
        self._on_end = on_end

    async def request(self, body: dict[str, Any], pseudonymized: dict[str, Any]) -> None:
        """Record what the request says that the run's earlier calls did not."""
        items = request_items(body)
        conversation = conversation_fingerprint(items)
        again, *said = await self._store.said(
            self._run_id, [conversation, *(item.fingerprint for item in items)]
        )
        # The latest turn is new input even if it says what was said before, unless the
        # whole request is the same: then it is a retry.
        new = [i for i, item in enumerate(items) if not said[i] or (item.latest and not again)]
        lines = [
            Line(
                self._text(items[i].entry),
                items[i].fingerprint,
                "new-conversation" if items[i].latest else "new",
            )
            for i in new
        ]
        await self._reserve(ENTRY_OVERHEAD + sum(line.size for line in lines) + ANSWER_BYTES)
        stored = await self._append(lines, conversation)
        # Pseudonymizing changes texts and never adds or removes a block.
        seen = request_items(pseudonymized)
        self._trace.input = [told(seen[i]) for i, kept in zip(new, stored, strict=True) if kept]

    async def message(self, body: dict[str, Any], raw: dict[str, Any]) -> None:
        """Record an answer that is one JSON message: as the agent gets it, and ``raw``."""
        await self._answered(message_items(body), raw.get("model"))
        self._trace.output += map(told, message_items(raw))
        self._trace.model = raw.get("model")
        usage = raw.get("usage")
        self._trace.usage = cast(dict[str, object], usage) if isinstance(usage, dict) else {}

    async def events(self, text: str) -> None:
        """Record what these server-sent events complete, as the agent gets them."""
        self._unstored += self._streamed.feed(text)
        await self._store_streamed()

    def raw_line(self, line: str) -> None:
        """Take in a line of the answer's events as the model sent it, for the trace."""
        self._trace.output += map(told, self._raw.feed(line + "\n"))

    async def error(self, status: int, body: object, raw: object = None) -> None:
        """Record that the call got an error instead of a message."""
        await self._answered([error_entry(status, body)])
        self._trace.output.append(error_entry(status, body if raw is None else raw))

    async def refused(self, status: int, full: RunLogFullError) -> None:
        """Record that the log has no room for more of this call, and a ``gap`` for what the
        agent got of it. This is stored all the same: it is small, and a run whose log is full
        gets no further call."""
        entry = error_entry(status, {"error": {"message": str(full)}})
        gap = {"type": "gap", "source": "model_traffic", "text": str(full)}
        with anyio.CancelScope(shield=True):
            entries = [gap, entry] if self._unstored else [entry]
            await self._store.append(self._run_id, [Line(self._text(each)) for each in entries])
            self._unstored = []
        self._trace.output.append(entry)

    async def end(self) -> None:
        """End the call, unless what the agent got of it cannot be stored: see above."""
        self._trace.output += map(told, self._raw.cut_off())
        if self._raw.model is not None:
            self._trace.model, self._trace.usage = self._raw.model, self._raw.usage
        try:
            self._unstored += self._streamed.cut_off()
            await self._store_streamed()
        except RunLogFullError as full:
            await self.refused(200, full)
        finally:
            if self._on_end is not None:
                self._on_end(self._trace)
        await self._store.end_call(self._run_id, unused=self._room)

    async def _store_streamed(self) -> None:
        # An agent that hangs up cancels this: not before it is known what is stored.
        with anyio.CancelScope(shield=True):
            await self._answered(self._unstored, self._streamed.model)
            self._unstored = []

    async def _answered(self, items: Sequence[Item | Entry], model: object = None) -> None:
        """Store what the model answered; ``model`` is the one the answer names."""
        if isinstance(model, str) and MODEL_NAME.fullmatch(model):
            items = [_answered_by(item, model) for item in items]
        # The agent sends an item back with its next call: then it is not new.
        lines = [
            Line(self._text(item.entry), item.fingerprint)
            if isinstance(item, Item)
            else Line(self._text(item))
            for item in items
        ]
        if not lines:
            return
        missing = sum(line.size for line in lines) - self._room
        if missing > 0:
            await self._reserve(missing)
        await self._append(lines)

    async def _reserve(self, size: int) -> None:
        await self._store.reserve(self._run_id, size)
        self._room += size

    async def _append(self, lines: Sequence[Line], conversation: str | None = None) -> list[bool]:
        """Store ``lines``, for which there is room."""
        size = sum(line.size for line in lines) + (ENTRY_OVERHEAD if conversation else 0)
        stored = await self._store.append(
            self._run_id, lines, reserved=size, conversation=conversation
        )
        self._room -= size
        return stored

    def _text(self, entry: Entry) -> str:
        call = {} if entry["type"] == "gap" else {"model_call": self._model_call}
        return stored_form({**call, **entry})


def _answered_by(item: Item | Entry, model: str) -> Item | Entry:
    """``item`` with the model that said it, unless it is an error."""
    entry = item.entry if isinstance(item, Item) else item
    if entry["type"] == "model_error":
        return item
    said = {**entry, "model": model}
    return replace(item, entry=said) if isinstance(item, Item) else said


def stored_form(entry: Entry) -> str:
    """``entry`` as it is stored: with the time, as JSON, without anything shaped like an
    Anthropic key, and as valid Unicode."""
    ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    text = json.dumps({"ts": ts, **entry}, ensure_ascii=False, separators=(",", ":"))
    return _KEY.sub(REDACTED, text).encode("utf-8", "surrogatepass").decode("utf-8", "replace")
