"""``amp follow``: a run's log on the terminal, from its first entry until the run has ended
(``docs/run-interface.md``, The run log).

What an entry says comes from the agent, the model and the files they read, so none of it
may act on the terminal: control characters are shown as escapes, and text is indented, so
that it cannot pass for an entry of its own.
"""

import json
import time
from collections.abc import Callable, Iterator
from typing import Any, TextIO, cast

import httpx2

from amp_cli.run_interface import RUN_INTERFACE

Entry = dict[str, Any]

POLL_INTERVAL_S = 0.5
#: How much of a text the readable view shows. ``--json`` has it all.
MAX_LINES = 20
MAX_LINE_LENGTH = 400
#: An answer of the service's that is not a refusal; a refusal is raised.
Accepted = Callable[[httpx2.Response], httpx2.Response]


def entries_until_the_end(
    http: httpx2.Client, run_id: str, accepted: Accepted
) -> Iterator[Entry | None]:
    """The run's entries from the first on, as they come, until the run has ended. None each
    time there is no further one yet."""
    following = 1
    while True:
        # The status first: when it is final, the log that is read after it is complete.
        run = accepted(http.get(f"{RUN_INTERFACE}/runs/{run_id}")).json()
        while True:
            log = accepted(
                http.get(f"{RUN_INTERFACE}/runs/{run_id}/log", params={"from": following})
            )
            entries = [cast(Entry, json.loads(line)) for line in log.text.split("\n") if line]
            if not entries:
                break
            yield from entries
            following = int(entries[-1]["sequence"]) + 1
        if run["status"] != "running":
            return
        yield None
        time.sleep(POLL_INTERVAL_S)


def show(entry: Entry, out: TextIO) -> None:
    """One entry, for people."""
    kind = str(entry.get("type"))
    notes = [str(entry["tool"])] if kind == "tool_call" else []
    if entry.get("tool_call_id") is not None:
        notes.append(f"({entry['tool_call_id']})")
    if entry.get("is_error") is True:
        notes.append("failed")
    if entry.get("complete") is False:
        notes.append("incomplete")
    if kind == "model_error":
        notes.append(str(entry.get("status")))
    if entry.get("omitted"):
        notes.append(f"without {', '.join(map(str, entry['omitted']))}")
    head = " ".join([str(entry.get("ts")), kind.replace("_", " "), *notes])
    print(f"{entry.get('sequence'):>5}  {harmless(head, breaks=False)}", file=out)
    text = entry.get("text")
    if kind == "tool_call":
        text = _tool_input(entry.get("input"))
    lines = harmless(str(text or "")).split("\n") if text else []
    for line in lines[:MAX_LINES]:
        cut = "..." if len(line) > MAX_LINE_LENGTH else ""
        print(f"       {line[:MAX_LINE_LENGTH]}{cut}", file=out)
    if len(lines) > MAX_LINES:
        print(f"       ({len(lines) - MAX_LINES} more lines: --json)", file=out)
    out.flush()


def _tool_input(value: object) -> str:
    """A tool call's input: one line per field, so that a command reads as it was meant."""
    if not isinstance(value, dict):
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return "\n".join(
        f"{name}: {field if isinstance(field, str) else json.dumps(field, ensure_ascii=False)}"
        for name, field in cast(dict[str, object], value).items()
    )


def harmless(text: str, *, breaks: bool = True) -> str:
    """``text`` with everything but printable characters (and line breaks) as escapes."""
    text = text.replace("\t", "    ") if breaks else text
    return "".join(
        c if c.isprintable() or (breaks and c == "\n") else c.encode("unicode_escape").decode()
        for c in text
    )
