"""A run's model traffic in Langfuse, in pseudonymized form only.

One trace per run (its id follows from the run id, and its session is the run id), one
generation per model call: as input what the request said that was new, as output what the
model answered, both as the run log's entries (:mod:`amp_pii_service.conversation`).

The entries are made from what the model saw and wrote: the pseudonymized request, and the
answer before its pseudonyms are replaced by their values. That still leaves strings that
were never scanned: a tool call's id, a name the model came up with itself, and what the box
puts where the PII service passes it on as it is, such as a thinking block of its own. So:

- What is in an entry as JSON, a block of a kind that has no text, is left out (:func:`told`).
- Every other string goes through the detector, whether the request's pseudonymization has
  covered it or not. That happens after the call, so it costs the run no time.
- A value found only here gets its pseudonym here only (:class:`TraceMapping`): what the
  model gets does not depend on whether somebody watches.
"""

import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from amp_common.keys import ANTHROPIC_KEY_SHAPE
from amp_common.redaction import REDACTED

from amp_pii_service.conversation import Entry, Item
from amp_pii_service.mapping import MappingStore

#: A longer text is cut: a trace is for reading, the run log has it all.
MAX_TEXT_LENGTH = 100_000
_KEY = re.compile(ANTHROPIC_KEY_SHAPE)
#: The fields of an entry that hold what the agent or the model wrote.
_SAID = ("text", "tool_call_id", "tool", "input")
_LEFT_OUT = "(only in the run log)"
#: What a model can be called.
MODEL_NAME = re.compile(r"[A-Za-z0-9._:/@-]{1,100}")
#: Texts in pseudonymized form.
Mask = Callable[[Sequence[str]], Awaitable[list[str]]]


def told(item: Item | Entry) -> Entry:
    """The entry for the trace: without what is in it as JSON."""
    if not isinstance(item, Item):
        return item
    if not item.as_json:
        return item.entry
    return {**item.entry, "input" if item.entry["type"] == "tool_call" else "text": _LEFT_OUT}


class TraceMapping:
    """A session's pseudonyms, and those of values that only its traces hold, which the
    session never gets."""

    def __init__(self, store: MappingStore) -> None:
        self._store = store

    async def pseudonymize(self, session: str, values: Mapping[str, str]) -> dict[str, str]:
        known = await self._store.pseudonymize(session, {})
        new = {value: kind for value, kind in values.items() if value not in known}
        return {**await self._store.pseudonymize(f"{session}\x00trace", new), **known}

    async def reidentify(self, session: str, pseudonyms: Iterable[str]) -> dict[str, str]:
        return await self._store.reidentify(session, pseudonyms)


@dataclass
class CallTrace:
    """One model call, collected while it passes. Not for a trace before :meth:`masked`."""

    #: From the pseudonymized request: what the model saw, by :func:`told`.
    input: list[Entry] = field(default_factory=lambda: [])
    #: From the answer as the model wrote it, by :func:`told`.
    output: list[Entry] = field(default_factory=lambda: [])
    model: object = None
    usage: Mapping[str, object] = field(default_factory=lambda: {})

    async def masked(self, mask: Mask) -> "CallTrace":
        """The same with every string pseudonymized."""
        unscanned: list[Any] = [
            [[entry.get(name) for name in _SAID] for entry in entries]
            for entries in (self.input, self.output)
        ]
        unscanned.append(self.model)
        found: set[str] = set()
        _strings(unscanned, lambda text: found.add(text) or text)
        wanted = sorted(found)
        known = dict(zip(wanted, await mask(wanted), strict=True)) if wanted else {}
        asked, said, model = _strings(unscanned, known.__getitem__)

        def shown(entries: list[Entry], masked: list[list[Any]]) -> list[Entry]:
            return [
                _presentable({**entry, **dict(zip(_SAID, values, strict=True))})
                for entry, values in zip(entries, masked, strict=True)
            ]

        return CallTrace(
            input=shown(self.input, asked),
            output=shown(self.output, said),
            model=model if isinstance(model, str) and MODEL_NAME.fullmatch(model) else None,
            usage=self.usage,
        )


def _strings(value: Any, change: Callable[[str], str]) -> Any:
    """Every string in a JSON value changed, object keys too."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_strings(item, change) for item in cast(list[Any], value)]
    if isinstance(value, dict):
        return {
            change(key): _strings(item, change) for key, item in cast(dict[str, Any], value).items()
        }
    return value


def _presentable(entry: Entry) -> Entry:
    shown = {name: value for name, value in entry.items() if value is not None}
    return _strings(shown, lambda text: _KEY.sub(REDACTED, text)[:MAX_TEXT_LENGTH])


class CallObservation(Protocol):
    """A model call that is being traced."""

    def end(self, call: CallTrace, *, end_ns: int) -> None:
        """Send it, as it is: ``call`` must be :meth:`~CallTrace.masked`."""
        ...


class RunTracer(Protocol):
    """Traces the model calls of runs."""

    def start(self, run_id: str, model_call: int) -> CallObservation: ...
