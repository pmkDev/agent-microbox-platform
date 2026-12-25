"""What a run's checks came to, for people, and whether they all passed.

The commands and what they print come from the repository and the agent's patch, so none of it
may act on the terminal, nor pass for a line of ``amp``'s own.
"""

import json
from typing import TextIO, cast

import httpx2

from amp_cli.follow import MAX_LINE_LENGTH, Accepted, harmless
from amp_cli.run_interface import RUN_INTERFACE

#: How much of the end of a check's output is shown.
MAX_OUTPUT_LINES = 100


def passed(run: dict[str, object]) -> bool:
    """Whether no check speaks against the run's patch."""
    return all(check.get("result") == "passed" for check in _entries(run.get("checks")))


def show_checks(
    http: httpx2.Client, run: dict[str, object], accepted: Accepted, err: TextIO
) -> None:
    """One line for each check of the ended ``run``, with the output of one that did not pass."""
    checks = _entries(run.get("checks"))
    if not checks:
        return
    outputs: dict[object, dict[str, object]] = {}
    if not passed(run):
        path = f"{RUN_INTERFACE}/runs/{run['run_id']}/outputs/checks"
        lines = accepted(http.get(path)).text.split("\n")
        outputs = {
            entry["name"]: entry for entry in _entries([*map(json.loads, filter(None, lines))])
        }
    for check in checks:
        _show(check, outputs.get(check["name"], {}), err)
    if not passed(run):
        print("amp: the patch does not pass its checks; it is kept all the same", file=err)


def _show(check: dict[str, object], stored: dict[str, object], err: TextIO) -> None:
    seconds = cast(int, check.get("duration_ms") or 0) / 1000
    exit_code = check.get("exit_code")
    said = f", exit {exit_code}" if exit_code not in (None, 0) else ""
    line = f"{check['name']}: {check['result']} ({seconds:.1f} s{said}): {check['command']}"
    print(f"amp: check {harmless(line, breaks=False)}", file=err)
    if check["result"] == "passed":
        return
    if check.get("error"):
        print(f"       {harmless(str(check['error']), breaks=False)}", file=err)
    if stored.get("omitted_bytes"):
        print(f"       (the first {stored['omitted_bytes']} bytes were not kept)", file=err)
    output = harmless(str(stored.get("output") or "")).rstrip("\n")
    lines = output.split("\n") if output else []
    more = max(0, len(lines) - MAX_OUTPUT_LINES)
    if more:
        print(f"       ({more} lines before these: the run's output `checks`)", file=err)
    for shown in lines[more:]:
        cut = "..." if len(shown) > MAX_LINE_LENGTH else ""
        print(f"       | {shown[:MAX_LINE_LENGTH]}{cut}", file=err)


def _entries(value: object) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], value or [])
