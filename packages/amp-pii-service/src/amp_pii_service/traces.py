"""A run's model traffic in Langfuse, in pseudonymized form only.

One trace per run (its id follows from the run id, and its session is the run id), one
generation per model call: as input what the request said that was new, as output what the
model answered, both as the run log's entries (:mod:`amp_pii_service.conversation`).

The entries are made from what the model saw and wrote: the pseudonymized request, and the
answer before its pseudonyms are replaced by their values. That still leaves strings that
were never scanned, such as a tool call's id, or a name the model came up with itself. So
every string but the ones the request's pseudonymization already covered goes through the
detector once more, after the call, so that it costs the run no time.
"""

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from amp_common.keys import ANTHROPIC_KEY_SHAPE
from amp_common.redaction import REDACTED

from amp_pii_service.conversation import Entry

#: A longer text is cut: a trace is for reading, the run log has it all.
MAX_TEXT_LENGTH = 100_000
_KEY = re.compile(ANTHROPIC_KEY_SHAPE)
#: The fields of an answer's entries that hold what the model wrote.
_SAID = ("text", "tool_call_id", "tool", "input")
_MODEL = re.compile(r"[A-Za-z0-9._:/@-]{1,100}")
#: Texts in pseudonymized form.
Mask = Callable[[Sequence[str]], Awaitable[list[str]]]


@dataclass
class CallTrace:
    """One model call, collected while it passes. Not for a trace before :meth:`masked`."""

    #: From the pseudonymized request: its texts are what the model saw.
    input: list[Entry] = field(default_factory=lambda: [])
    #: From the answer as the model wrote it.
    output: list[Entry] = field(default_factory=lambda: [])
    model: object = None
    usage: Mapping[str, object] = field(default_factory=lambda: {})

    async def masked(self, mask: Mask) -> "CallTrace":
        """The same with every string that nobody has scanned yet pseudonymized."""
        unscanned: list[Any] = [
            [entry.get("tool_call_id") for entry in self.input],
            [[entry.get(name) for name in _SAID] for entry in self.output],
            self.model,
        ]
        found: set[str] = set()
        _strings(unscanned, lambda text: found.add(text) or text)
        wanted = sorted(found)
        known = dict(zip(wanted, await mask(wanted), strict=True)) if wanted else {}
        ids, said, model = _strings(unscanned, known.__getitem__)
        return CallTrace(
            input=[
                _presentable({**_told(entry), "tool_call_id": tool_call_id})
                for entry, tool_call_id in zip(self.input, ids, strict=True)
            ],
            output=[
                _presentable({**entry, **dict(zip(_SAID, values, strict=True))})
                for entry, values in zip(self.output, said, strict=True)
            ],
            model=model if isinstance(model, str) and _MODEL.fullmatch(model) else None,
            usage=self.usage,
        )


def _told(entry: Entry) -> Entry:
    if entry["type"] == "altered_history":
        # It can hold what the PII service passes on unscanned: thinking, and object keys.
        return {**entry, "text": "(only in the run log)"}
    return entry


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
