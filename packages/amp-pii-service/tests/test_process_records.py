"""What a box's process recorder reports, on its way into the run log: only from the run's
forwarder, each report once, and never on the way to Langfuse.

The reports are those of agent-microbox's docs/process-recorder.md, protocol 1.
"""

from typing import Any

import httpx
import pytest
from amp_common.limits import Limit, Limiter
from amp_pii_service import run_log_store
from amp_pii_service.app import PROCESS_RECORDS
from amp_pii_service.testing import (
    ServePii,
    forwarder_headers,
    rag_agent_headers,
    sandbox_service_headers,
)
from amp_pii_service.testing.run_log import RUN, Agent, entries, model, read, text

Report = dict[str, Any]


def start(seq: int, parent: int | None, *argv: str, **more: Any) -> Report:
    return {
        **{"type": "start", "seq": seq, "time_ms": 1798061076183, "pid": 512, "ppid": 498},
        **{"uid": 1000, "parent": parent, "replaced": False, "exe": "/usr/bin/ls"},
        **{"argv": list(argv), "argv_truncated": False, **more},
    }


def ended(seq: int, process: int, outcome: Any) -> Report:
    return {
        **{"type": "exit", "seq": seq, "time_ms": 1798061076187, "start": process},
        "outcome": outcome,
    }


def end(seq: int, **more: Any) -> Report:
    return {
        **{"type": "end", "seq": seq, "time_ms": 1798061078000, "starts": 1, "lost": 0},
        **{"left_running": 0, **more},
    }


def report(pii: str, *records: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.post(
        f"{pii}{PROCESS_RECORDS}",
        json={"records": list(records)},
        headers=forwarder_headers(RUN) if headers is None else headers,
        timeout=30,
    )


def test_each_start_and_exit_is_an_entry(serve_pii: ServePii) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        answer = report(
            pii,
            start(1, 0, "ls", "/nonexistent"),
            start(2, 1, "sh", "-c", "é\n\x1b", replaced=True, argv_truncated=True, new="field"),
            start(3, None, "true"),
            ended(4, 1, {"code": 2}),
            ended(5, 2, {"signal": 11}),
            ended(6, 3, "unknown"),
            {"type": "of-a-later-recorder", "seq": 7},
        )
        found = entries(pii)
        state = read(pii)["recording"]

    assert answer.status_code == 204
    assert found == [
        {
            **{"type": "process_start", "process": 1, "parent": 0, "replaced": False},
            **{"exe": "/usr/bin/ls", "argv": ["ls", "/nonexistent"], "argv_truncated": False},
            "started_at": "2026-12-23T21:24:36.183Z",
        },
        {
            **{"type": "process_start", "process": 2, "parent": 1, "replaced": True},
            **{"exe": "/usr/bin/ls", "argv": ["sh", "-c", "é\n\x1b"], "argv_truncated": True},
            "started_at": "2026-12-23T21:24:36.183Z",
        },
        {
            **{"type": "process_start", "process": 3, "parent": None, "replaced": False},
            **{"exe": "/usr/bin/ls", "argv": ["true"], "argv_truncated": False},
            "started_at": "2026-12-23T21:24:36.183Z",
        },
        {
            **{"type": "process_exit", "process": 1, "exit_code": 2, "signal": None},
            "ended_at": "2026-12-23T21:24:36.187Z",
        },
        {
            **{"type": "process_exit", "process": 2, "exit_code": None, "signal": 11},
            "ended_at": "2026-12-23T21:24:36.187Z",
        },
        {
            **{"type": "process_exit", "process": 3, "exit_code": None, "signal": None},
            "ended_at": "2026-12-23T21:24:36.187Z",
        },
    ]
    assert state == "open"


def test_a_report_that_comes_again_adds_only_what_is_new(serve_pii: ServePii) -> None:
    """The recorder repeats a request whose answer got lost."""
    first, second, third = start(1, 0, "a"), start(2, 1, "b"), start(3, 1, "c")
    with serve_pii("http://127.0.0.1:9") as pii:
        for records in ([first, second], [first, second], [first, second, third]):
            assert report(pii, *records).status_code == 204
        found = entries(pii)

    assert [entry["argv"] for entry in found] == [["a"], ["b"], ["c"]]


def test_the_log_says_what_the_recording_does_not_have(serve_pii: ServePii) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        report(pii, start(1, 0, "a"), {"type": "lost", "seq": 2, "time_ms": 1, "count": 3})
        report(pii, start(5, 1, "b"))
        report(pii, end(6, lost=3, left_running=2))
        found = entries(pii)
        state = read(pii)["recording"]

    assert [entry["type"] for entry in found] == [
        *("process_start", "gap", "gap", "process_start", "gap"),
    ]
    gaps = [entry for entry in found if entry["type"] == "gap"]
    assert {gap["source"] for gap in gaps} == {"process_starts"}
    assert [gap["text"] for gap in gaps] == [
        "at least 3 reports of the box's kernel about programs that started or ended are lost",
        "the PII service does not have the process recorder's reports 3 to 4: programs can be"
        " missing here",
        "2 processes of the agent could not be ended: what they did after is not recorded",
    ]
    assert state == "ended"


def test_a_complete_recording_has_no_gap(serve_pii: ServePii) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        report(pii, start(1, 0, "a"), ended(2, 1, {"code": 0}), end(3))
        assert [entry["type"] for entry in entries(pii)] == ["process_start", "process_exit"]
        assert read(pii)["recording"] == "ended"


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"authorization": "Bearer dummy-secret-0000", "x-run-id": RUN}, 401),
        ({**rag_agent_headers("chat-1"), "x-run-id": RUN}, 403),
        ({**sandbox_service_headers(), "x-run-id": RUN}, 403),
        ({**forwarder_headers(RUN), "x-run-id": "run 1"}, 400),
    ],
    ids=["nobody", "the-agent-s-key", "rag-agent", "sandbox-service", "no-run"],
)
def test_only_a_run_s_forwarder_reports(
    headers: dict[str, str], status: int, serve_pii: ServePii
) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        assert report(pii, start(1, 0, "a"), headers=headers).status_code == status
        assert entries(pii) == []


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"type": "start"},
        {"type": "start", "seq": 0},
        {**start(1, 0, "a"), "argv": "a"},
        {**start(1, 0, "a"), "argv": [1]},
        {**start(1, 0, "a"), "parent": "0"},
        {**start(1, 0, "a"), "exe": None},
        {**start(1, 0, "a"), "time_ms": 10**30},
        ended(1, 1, {"code": "0"}),
        ended(1, 1, None),
        {"type": "lost", "seq": 1, "count": None},
    ],
)
def test_what_is_no_report_is_refused_whole(record: Any, serve_pii: ServePii) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        assert report(pii, record, start(2, 0, "b")).status_code == 400
        assert entries(pii) == []


def test_reports_have_no_rate_limit_and_take_none_from_the_model_calls(
    serve_pii: ServePii,
) -> None:
    """A recorder that gets a 429 ends its run."""
    one = Limiter({name: Limit(per_second=0.01, burst=1) for name in ("key", "session")})
    with model([text("Hi.")]) as (upstream, _), serve_pii(upstream, limiter=one) as pii:
        assert {report(pii, start(n, 0, "a")).status_code for n in range(1, 9)} == {204}
        Agent(pii).call(text("Hello."))


def test_a_full_log_takes_no_report_and_says_whether_to_repeat_it(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_PENDING_BYTES", 2000)
    monkeypatch.setattr(run_log_store, "MAX_RUN_BYTES", 3000)
    with serve_pii("http://127.0.0.1:9") as pii:
        assert report(pii, start(1, 0, "x" * 1500)).status_code == 204
        assert report(pii, start(2, 0, "x" * 1000)).status_code == 503
        page = read(pii)
        read(pii, stream=page["stream"], after=1)
        assert report(pii, start(2, 0, "x" * 1000)).status_code == 204
        read(pii, stream=page["stream"], after=2)
        assert report(pii, start(3, 0, "x" * 1000)).status_code == 403
        assert httpx.post(
            f"{pii}{PROCESS_RECORDS}",
            content=b" " * (16 * 1024 * 1024 + 1),
            headers=forwarder_headers(RUN),
            timeout=30,
        ).status_code == 413  # fmt: skip


def test_a_large_report_is_stored_step_by_step(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorder sends up to 8 MiB at once, about what may wait."""
    monkeypatch.setattr("amp_pii_service.process_records.STEP_BYTES", 100)
    records = [start(n, 0, str(n)) for n in range(1, 51)]
    with serve_pii("http://127.0.0.1:9") as pii:
        assert report(pii, *records).status_code == 204
        assert [entry["process"] for entry in entries(pii)] == list(range(1, 51))


def test_what_is_shaped_like_an_anthropic_key_is_not_in_the_log(serve_pii: ServePii) -> None:
    key = "sk-ant-" + "dummy0000" * 5
    with serve_pii("http://127.0.0.1:9") as pii:
        report(pii, start(1, 0, "curl", "-H", f"x-api-key: {key}"))
        [entry] = entries(pii)
    assert entry["argv"] == ["curl", "-H", "x-api-key: [REDACTED]"]
