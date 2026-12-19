"""The event-file parser against real agent-microbox event files (fixtures/microbox-events-v1).

agent-microbox owns the format, so this is the one module tested below the exporter's seam.
"""

import json
from pathlib import Path

import pytest
from amp_exporter.events import (
    Denial,
    RejectedFileError,
    RejectReason,
    RunFinished,
    RunSummary,
    SecretViolation,
    parse_event_file,
    parse_run_summary,
)

FIXTURES = Path(__file__).parent / "fixtures" / "microbox-events-v1"
EGRESS_RUN = "20261219T193214Z-c2a603e947f80a03"


ALL_RUNS = sorted(p.name.removesuffix(".jsonl") for p in FIXTURES.glob("*.jsonl"))


def fixture(run_id: str, suffix: str = ".jsonl") -> bytes:
    return (FIXTURES / f"{run_id}{suffix}").read_bytes()


def test_a_real_event_file_yields_its_denials_secret_violations_and_result() -> None:
    events = parse_event_file(fixture(EGRESS_RUN))

    assert events.run_id == EGRESS_RUN
    assert events.denials == (
        Denial("dns", "blocked.example.net"),
        Denial("dns", "blocked.example.net"),
        Denial("dns", "example.com"),
        Denial("dns", "secretdata-4f2a.exfil.example.net"),
        Denial("dns", "example.com"),
        Denial("dns", "example.com"),
        Denial("tcp", "172.66.147.243"),
        Denial("tcp", "172.66.147.243"),
        Denial("tcp", "example.org"),
        Denial("tcp", "1.1.1.1"),
        Denial("tcp", "169.254.169.254"),
        Denial("tcp", "denied-sni.example.com"),
    )
    assert events.egress_allowed == ("example.org",)
    assert events.secret_violations == (SecretViolation("CLAUDE_CODE_OAUTH_TOKEN", "example.net"),)
    assert events.finished == RunFinished(status="succeeded", exit_code=0, duration_ms=85)


def with_first_record(data: bytes, **changes: object) -> bytes:
    """``data`` with fields of its first record replaced (a value of ``...`` drops the field)."""
    lines = data.decode().splitlines()
    record = json.loads(lines[0])
    for key, value in changes.items():
        if value is ...:
            del record[key]
        else:
            record[key] = value
    lines[0] = json.dumps(record)
    return ("\n".join(lines) + "\n").encode()


@pytest.mark.parametrize("version", [2, 0, "1", 1.0, True, None, ...])
def test_an_unknown_schema_version_rejects_the_whole_file(version: object) -> None:
    data = with_first_record(fixture(EGRESS_RUN), schema_version=version)

    with pytest.raises(RejectedFileError) as rejected:
        parse_event_file(data)

    assert rejected.value.reason is RejectReason.UNKNOWN_SCHEMA_VERSION


@pytest.mark.parametrize("run_id", ALL_RUNS)
def test_every_real_event_file_parses_and_agrees_with_its_run_summary(run_id: str) -> None:
    events = parse_event_file(fixture(run_id))
    summary = parse_run_summary(fixture(run_id, ".summary.json"))

    assert events.run_id == summary.run_id == run_id
    assert events.finished is not None
    assert (events.finished.status, events.finished.exit_code) == (
        summary.status,
        summary.exit_code,
    )


def test_real_run_summaries_carry_status_and_exit_code() -> None:
    assert parse_run_summary(fixture("20261219T194014Z-7eb8925d1b9a824c", ".summary.json")) == (
        RunSummary("20261219T194014Z-7eb8925d1b9a824c", "preflight_failed", 3)
    )


def test_an_unknown_schema_version_rejects_a_run_summary() -> None:
    data = with_first_record(fixture(EGRESS_RUN, ".summary.json"), schema_version=2)

    with pytest.raises(RejectedFileError) as rejected:
        parse_run_summary(data)

    assert rejected.value.reason is RejectReason.UNKNOWN_SCHEMA_VERSION


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff\xfe not utf-8\n",
        b"not json\n",
        b"[1, 2]\n",
        b'{"schema_version": NaN}\n',
        b"[" * 100_000 + b"\n",
    ],
    ids=["empty", "not-utf8", "not-json", "not-object", "nan", "deeply-nested"],
)
def test_input_that_is_not_an_event_file_is_rejected_as_malformed(data: bytes) -> None:
    with pytest.raises(RejectedFileError) as rejected:
        parse_event_file(data)

    assert rejected.value.reason is RejectReason.MALFORMED


def test_a_truncated_last_line_rejects_the_file() -> None:
    data = fixture(EGRESS_RUN).rstrip(b"\n")[:-10]

    with pytest.raises(RejectedFileError) as rejected:
        parse_event_file(data)

    assert rejected.value.reason is RejectReason.MALFORMED


def test_a_record_of_another_run_rejects_the_file() -> None:
    data = with_first_record(fixture(EGRESS_RUN), run_id="20261219T000000Z-0000000000000000")

    with pytest.raises(RejectedFileError) as rejected:
        parse_event_file(data)

    assert rejected.value.reason is RejectReason.RUN_ID_MISMATCH


def replace_record(data: bytes, record_type: str, **changes: object) -> bytes:
    """``data`` with fields of its first record of ``record_type`` replaced."""
    lines = data.decode().splitlines()
    for index, line in enumerate(lines):
        record = json.loads(line)
        if record["type"] == record_type:
            record.update(changes)
            lines[index] = json.dumps(record)
            break
    return ("\n".join(lines) + "\n").encode()


@pytest.mark.parametrize(
    ("record_type", "changes"),
    [
        ("denial", {"destination": 42}),
        ("denial", {"destination": ""}),
        ("denial", {"kind": "udp"}),
        ("secret_violation", {"secret": None}),
        ("run_finished", {"exit_code": True}),
        ("run_finished", {"duration_ms": -1}),
        ("run_finished", {"duration_ms": "85"}),
        ("run_finished", {"denials": {"dns": 6, "tcp": 6}}),
        ("run_started", {"run_id": "../../etc/passwd"}),
    ],
)
def test_a_field_of_the_wrong_shape_rejects_the_file(
    record_type: str, changes: dict[str, object]
) -> None:
    data = replace_record(fixture(EGRESS_RUN), record_type, **changes)

    with pytest.raises(RejectedFileError) as rejected:
        parse_event_file(data)

    assert rejected.value.reason in {RejectReason.INVALID_RECORD, RejectReason.RUN_ID_MISMATCH}


def test_a_missing_denial_record_is_caught_by_the_run_finished_counts() -> None:
    lines = fixture(EGRESS_RUN).decode().splitlines()
    first_denial = next(i for i, line in enumerate(lines) if '"type":"denial"' in line)
    data = ("\n".join(lines[:first_denial] + lines[first_denial + 1 :]) + "\n").encode()

    with pytest.raises(RejectedFileError) as rejected:
        parse_event_file(data)

    assert rejected.value.reason is RejectReason.COUNT_MISMATCH


def test_unknown_record_types_and_fields_are_ignored_as_additive() -> None:
    extra = json.dumps(
        {
            "schema_version": 1,
            "run_id": EGRESS_RUN,
            "ts": "2026-12-19T19:32:14.400Z",
            "type": "something_new",
            "detail": "ignored",
        }
    )
    data = with_first_record(fixture(EGRESS_RUN), new_field={"nested": True}) + extra.encode()

    events = parse_event_file(data)

    assert events.finished == RunFinished(status="succeeded", exit_code=0, duration_ms=85)
