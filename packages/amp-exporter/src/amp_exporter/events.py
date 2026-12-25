"""Parser for agent-microbox event files and run summaries.

An event file is JSONL, one record per line, written by agent-microbox on the host
(agent-microbox's docs/configuration.md, "Events"); a run summary is the one-line
``microbox run --json`` output. Both are untrusted input here: every field is checked
before it is used, and a file that does not match the format exactly is rejected as a
whole with a reason, never repaired or guessed at.

Only ``schema_version`` 1 is accepted. A record of any other version rejects its file:
agent-microbox bumps the version on a breaking change (its INV-51), so a newer file may
mean something this parser does not know. Record types and fields the exporter does not
use are ignored, because agent-microbox adds them without a version bump.
"""

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn, cast

from amp_common.ids import RUN_ID

ACCEPTED_SCHEMA_VERSIONS = frozenset({1})

# <UTC start time>-<64 random bits>, as agent-microbox names runs.
_RUN_ID = RUN_ID
_DENIAL_KINDS = frozenset({"dns", "tcp"})


class RejectReason(StrEnum):
    """Why a stored file was rejected. Used as a metric label, so the set is closed."""

    UNKNOWN_SCHEMA_VERSION = "unknown_schema_version"
    MALFORMED = "malformed"
    INVALID_RECORD = "invalid_record"
    RUN_ID_MISMATCH = "run_id_mismatch"
    COUNT_MISMATCH = "count_mismatch"
    SUMMARY_MISMATCH = "summary_mismatch"
    TOO_LARGE = "too_large"
    UNREADABLE = "unreadable"


class RejectedFileError(Exception):
    """An event file or run summary that the exporter does not turn into metrics."""

    def __init__(self, reason: RejectReason, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


@dataclass(frozen=True)
class Denial:
    """A connection or DNS query the runtime denied."""

    kind: str
    destination: str


@dataclass(frozen=True)
class SecretViolation:
    """A placeholder sent to a host its secret is not bound to, blocked by the runtime."""

    secret: str
    destination: str


@dataclass(frozen=True)
class RunFinished:
    """How the run ended, from its ``run_finished`` record."""

    status: str
    exit_code: int
    duration_ms: int


@dataclass(frozen=True)
class EventFile:
    """What the exporter keeps of one run's event file."""

    run_id: str
    denials: tuple[Denial, ...]
    egress_allowed: tuple[str, ...]
    secret_violations: tuple[SecretViolation, ...]
    finished: RunFinished | None


@dataclass(frozen=True)
class RunSummary:
    """What the exporter keeps of one run summary."""

    run_id: str
    status: str
    exit_code: int


def _reject(reason: RejectReason, detail: str) -> NoReturn:
    raise RejectedFileError(reason, detail)


def _no_constant(name: str) -> NoReturn:
    _reject(RejectReason.MALFORMED, f"non-standard JSON constant {name}")


def _load_record(line: str, where: str) -> dict[str, object]:
    try:
        value: object = json.loads(line, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        _reject(RejectReason.MALFORMED, f"{where} is not JSON")
    if not isinstance(value, dict):
        _reject(RejectReason.MALFORMED, f"{where} is not a JSON object")
    record = cast(dict[str, object], value)
    version = record.get("schema_version")
    # bool is an int in Python; true must not pass as 1.
    if type(version) is not int or version not in ACCEPTED_SCHEMA_VERSIONS:
        _reject(RejectReason.UNKNOWN_SCHEMA_VERSION, f"{where} has an unknown schema_version")
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        _reject(RejectReason.INVALID_RECORD, f"{where} has no valid run_id")
    return record


def _str(record: dict[str, object], field: str, where: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value:
        _reject(RejectReason.INVALID_RECORD, f"{where}: {field} is not a non-empty string")
    return value


def _count(record: dict[str, object], field: str, where: str) -> int:
    value = record.get(field)
    if type(value) is not int or value < 0:
        _reject(RejectReason.INVALID_RECORD, f"{where}: {field} is not a non-negative integer")
    return value


def _decode_lines(data: bytes) -> list[str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        _reject(RejectReason.MALFORMED, "not UTF-8")
    lines = text.splitlines()
    if not lines:
        _reject(RejectReason.MALFORMED, "empty")
    return lines


def parse_event_file(data: bytes) -> EventFile:
    """Parse one event file, or raise :class:`RejectedFileError`."""
    run_id: str | None = None
    denials: list[Denial] = []
    allowed: list[str] = []
    violations: list[SecretViolation] = []
    finished: RunFinished | None = None
    announced: dict[str, int] | None = None
    for number, line in enumerate(_decode_lines(data), start=1):
        where = f"line {number}"
        record = _load_record(line, where)
        if run_id is None:
            run_id = cast(str, record["run_id"])
        elif record["run_id"] != run_id:
            _reject(RejectReason.RUN_ID_MISMATCH, f"{where} belongs to another run")
        _str(record, "ts", where)
        match _str(record, "type", where):
            case "denial":
                kind = _str(record, "kind", where)
                if kind not in _DENIAL_KINDS:
                    _reject(RejectReason.INVALID_RECORD, f"{where}: unknown denial kind")
                denials.append(Denial(kind, _str(record, "destination", where)))
            case "egress_allowed":
                allowed.append(_str(record, "destination", where))
            case "secret_violation":
                violations.append(
                    SecretViolation(
                        _str(record, "secret", where), _str(record, "destination", where)
                    )
                )
            case "run_finished":
                if finished is not None:
                    _reject(RejectReason.INVALID_RECORD, f"{where}: a second run_finished")
                exit_code = record.get("exit_code")
                if type(exit_code) is not int:
                    _reject(RejectReason.INVALID_RECORD, f"{where}: exit_code is not an integer")
                finished = RunFinished(
                    _str(record, "status", where), exit_code, _count(record, "duration_ms", where)
                )
                announced = _announced_counts(record, where)
            case _:
                pass
    if announced is not None:
        found = {
            "dns": sum(d.kind == "dns" for d in denials),
            "tcp": sum(d.kind == "tcp" for d in denials),
            "secret_violation": len(violations),
        }
        if announced != found:
            _reject(RejectReason.COUNT_MISMATCH, "run_finished counts differ from the events")
    return EventFile(cast(str, run_id), tuple(denials), tuple(allowed), tuple(violations), finished)


def _announced_counts(record: dict[str, object], where: str) -> dict[str, int] | None:
    """The ``denials`` counts of ``run_finished``; absent in files written before they existed."""
    if "denials" not in record:
        return None
    value = record["denials"]
    if not isinstance(value, dict):
        _reject(RejectReason.INVALID_RECORD, f"{where}: denials is not an object")
    counts = cast(dict[str, object], value)
    keys = ("dns", "tcp", "secret_violation")
    if set(counts) != set(keys):
        _reject(RejectReason.INVALID_RECORD, f"{where}: denials has other keys")
    return {key: _count(counts, key, where) for key in keys}


def parse_run_summary(data: bytes) -> RunSummary:
    """Parse one run summary (``microbox run --json``), or raise :class:`RejectedFileError`."""
    lines = _decode_lines(data)
    if len(lines) != 1:
        _reject(RejectReason.MALFORMED, "a run summary is one line")
    where = "summary"
    record = _load_record(lines[0], where)
    exit_code = record.get("exit_code")
    if type(exit_code) is not int:
        _reject(RejectReason.INVALID_RECORD, f"{where}: exit_code is not an integer")
    return RunSummary(cast(str, record["run_id"]), _str(record, "status", where), exit_code)


#: Versions of AMP's run metadata (``run.json``, written by the sandbox service) accepted.
ACCEPTED_METADATA_VERSIONS = frozenset({1})
# As the sandbox service accepts it: a short lower-case name, safe as a label value.
_SCENARIO = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class PiiCounts:
    """The run's model requests the PII service scanned, and the PII values it detected.

    Counts only: which values, and of which entity type, are never recorded.
    """

    model_requests: int
    detections: int


#: Counts above this are rejected: they could not be exact as a Prometheus sample.
_MAX_COUNT = 2**53


@dataclass(frozen=True)
class RunMetadata:
    """What AMP records about a run beside agent-microbox's outputs."""

    run_id: str
    scenario: str | None
    pii: PiiCounts | None = None
    #: A caller stopped the run, which agent-microbox's outputs do not know.
    stopped: bool = False


def parse_run_metadata(data: bytes) -> RunMetadata:
    """Parse AMP's run metadata (``run.json``), or raise :class:`RejectedFileError`.

    It is AMP's own object, not agent-microbox's, so it has its own version field
    (``amp_run_metadata``); fields the exporter does not use are ignored. ``pii``, when
    present, holds the run's PII counts (:class:`PiiCounts`): only runs whose model calls
    went through the PII service have them. ``stopped`` is there, and true, when a caller
    stopped the run.
    """
    text = "\n".join(_decode_lines(data))
    where = "run metadata"
    try:
        value: object = json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        _reject(RejectReason.MALFORMED, f"{where} is not JSON")
    if not isinstance(value, dict):
        _reject(RejectReason.MALFORMED, f"{where} is not a JSON object")
    record = cast(dict[str, object], value)
    version = record.get("amp_run_metadata")
    if type(version) is not int or version not in ACCEPTED_METADATA_VERSIONS:
        _reject(RejectReason.UNKNOWN_SCHEMA_VERSION, f"{where} has an unknown version")
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        _reject(RejectReason.INVALID_RECORD, f"{where} has no valid run_id")
    scenario = record.get("scenario")
    if scenario is not None and (
        not isinstance(scenario, str) or not _SCENARIO.fullmatch(scenario)
    ):
        _reject(RejectReason.INVALID_RECORD, f"{where}: scenario is not a short lower-case name")
    stopped = record.get("stopped", False)
    if not isinstance(stopped, bool):
        _reject(RejectReason.INVALID_RECORD, f"{where}: stopped is not true or false")
    pii = record.get("pii")
    if pii is None:
        return RunMetadata(run_id, scenario, stopped=stopped)
    if not isinstance(pii, dict):
        _reject(RejectReason.INVALID_RECORD, f"{where}: pii is not an object")
    counts = cast(dict[str, object], pii)
    requests = _count(counts, "model_requests", f"{where}, pii")
    detections = _count(counts, "detections", f"{where}, pii")
    if requests == 0 or requests > _MAX_COUNT or detections > _MAX_COUNT:
        _reject(RejectReason.INVALID_RECORD, f"{where}: pii counts out of range")
    return RunMetadata(run_id, scenario, PiiCounts(requests, detections), stopped)
