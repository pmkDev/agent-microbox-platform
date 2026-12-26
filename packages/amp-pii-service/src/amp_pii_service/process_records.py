"""The run log's second source: which programs started in a run's box (ADR-0017).

The box's process recorder reports them to the run's forwarder, which knows the recorder by
its key and passes the reports on as they are (agent-microbox's docs/process-recorder.md,
protocol 1). Here they become entries of the run log, next to those of the model traffic
(:mod:`amp_pii_service.run_log`) and in the order in which both arrive.

- Reports are numbered. One that comes again, because its answer got lost, is stored once,
  and numbers that are missing become a ``gap``.
- What the recorder says is missing becomes a ``gap`` too.
- A command line is written by the agent and can hold anything from the workspace. It goes
  into the run log and nowhere else: not into a log line, a trace or an error.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from amp_pii_service.conversation import Entry
from amp_pii_service.run_log import stored_form
from amp_pii_service.run_log_store import RunLogStore

SOURCE = "process_starts"
#: About how much is stored at once: the reports of one request can be more than has room.
STEP_BYTES = 1024 * 1024
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class NoReportError(ValueError):
    """The body is not a report of protocol 1. Says nothing of what is in it."""


@dataclass(frozen=True)
class _Report:
    number: int
    entries: list[Entry]
    ends: bool = False


async def store_reports(store: RunLogStore, run_id: str, body: bytes | bytearray) -> None:
    """Store what of ``body`` the run's log does not have yet. Raises :class:`NoReportError`
    before anything is stored, and
    :class:`~amp_pii_service.run_log_store.RunLogFullError` when the log has no room for the
    rest: then the same body can be sent again."""
    reports = _reports(body)
    while True:
        last = await store.last_report(run_id)
        reports = [report for report in reports if report.number > last]
        if not reports:
            return
        texts: list[str] = []
        size, reached, ended = 0, last, False
        for report in reports:
            entries = [*_missing(reached, report.number), *report.entries]
            texts += map(stored_form, entries)
            size += sum(len(text.encode()) for text in texts[len(texts) - len(entries) :])
            reached, ended = report.number, report.ends
            if size >= STEP_BYTES:
                break
        # If somebody else has stored a report since, this starts again after it.
        await store.append_reports(run_id, texts, after=last, last=reached, ended=ended)


def _gap(text: str) -> Entry:
    return {"type": "gap", "source": SOURCE, "text": text}


def _missing(last: int, number: int) -> list[Entry]:
    if number == last + 1:
        return []
    return [
        _gap(
            f"the PII service does not have the process recorder's reports {last + 1} to"
            f" {number - 1}: programs can be missing here"
        )
    ]


def _reports(body: bytes | bytearray) -> list[_Report]:
    try:
        records = cast(dict[str, Any], json.loads(body))["records"]
        reports = [_report(record) for record in cast(list[dict[str, Any]], records)]
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise NoReportError("the body must be a report of the process recorder") from None
    numbers = [report.number for report in reports]
    if numbers != sorted(set(numbers)):
        raise NoReportError("the reports must be in the order of their numbers")
    return reports


def _report(record: dict[str, Any]) -> _Report:
    number = _number(record["seq"], least=1)
    kind = record["type"]
    if kind == "start":
        return _Report(number, [_start(number, record)])
    if kind == "exit":
        return _Report(number, [_exit(record)])
    if kind == "lost":
        lost = (
            f"at least {_number(record['count'])} reports of the box's kernel about programs"
            " that started or ended are lost"
        )
        return _Report(number, [_gap(lost)])
    if kind == "end":
        left = _number(record["left_running"])
        still = (
            f"{left} processes of the agent could not be ended: what they did after is not recorded"
        )
        return _Report(number, [_gap(still)] if left else [], ends=True)
    # The protocol may grow: what is unknown is ignored, and its number is not missing.
    return _Report(number, [])


def _start(number: int, record: dict[str, Any]) -> Entry:
    parent = record["parent"]
    argv = cast(Sequence[object], record["argv"])
    if not isinstance(argv, list) or not all(isinstance(part, str) for part in argv):
        raise TypeError
    return {
        "type": "process_start",
        "process": number,
        "parent": None if parent is None else _number(parent),
        "replaced": record["replaced"] is True,
        "exe": _text(record["exe"]),
        "argv": argv,
        "argv_truncated": record["argv_truncated"] is True,
        "started_at": _time(record["time_ms"]),
    }


def _exit(record: dict[str, Any]) -> Entry:
    outcome = record["outcome"]
    ended = {} if outcome == "unknown" else cast(dict[str, Any], outcome)
    code, signal = ended.get("code"), ended.get("signal")
    return {
        "type": "process_exit",
        "process": _number(record["start"], least=1),
        "exit_code": None if code is None else _number(code),
        "signal": None if signal is None else _number(signal),
        "ended_at": _time(record["time_ms"]),
    }


def _number(value: object, *, least: int = 0) -> int:
    if type(value) is not int or value < least:
        raise TypeError
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError
    return value


def _time(milliseconds: object) -> str:
    moment = _EPOCH + timedelta(milliseconds=_number(milliseconds))
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
