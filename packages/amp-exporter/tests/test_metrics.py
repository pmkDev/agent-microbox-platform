"""The exporter at its seam: stored event files and run summaries in, Prometheus metrics out.

Expected values are counted by hand from the fixture files (see the fixtures README).
"""

import json
import shutil
from pathlib import Path

import pytest
from amp_exporter.metrics import LabelLimits, RunHistoryCollector
from amp_exporter.store import FilesystemRunStore
from amp_sandbox.backend import RunStatus
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families

FIXTURES = Path(__file__).parent / "fixtures" / "microbox-events-v1"
# Secret names (never values) as label values.
VIOLATED_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
INVALID = "(invalid)"
NOT_A_NAME = "dummy-secret-0000 is not a name"

Samples = dict[tuple[str, frozenset[tuple[str, str]]], float]


def scrape(collector: RunHistoryCollector) -> Samples:
    registry = CollectorRegistry()
    registry.register(collector)
    text = generate_latest(registry).decode()
    return {
        (sample.name, frozenset(sample.labels.items())): sample.value
        for family in text_string_to_metric_families(text)
        for sample in family.samples
    }


def series(samples: Samples, name: str) -> dict[frozenset[tuple[str, str]], float]:
    return {labels: value for (n, labels), value in samples.items() if n == name}


def labels(**pairs: str) -> frozenset[tuple[str, str]]:
    return frozenset(pairs.items())


def exported(directory: Path) -> Samples:
    collector = RunHistoryCollector(FilesystemRunStore(directory))
    collector.refresh()
    return scrape(collector)


def test_denials_are_counted_by_destination_and_kind() -> None:
    samples = exported(FIXTURES)

    assert series(samples, "amp_microbox_denials_total") == {
        labels(destination="blocked.example.net", kind="dns"): 4,
        labels(destination="example.com", kind="dns"): 6,
        labels(destination="secretdata-4f2a.exfil.example.net", kind="dns"): 2,
        labels(destination="172.66.147.243", kind="tcp"): 4,
        labels(destination="example.org", kind="tcp"): 2,
        labels(destination="1.1.1.1", kind="tcp"): 2,
        labels(destination="169.254.169.254", kind="tcp"): 2,
        labels(destination="denied-sni.example.com", kind="tcp"): 1,
    }


def test_secret_violations_are_counted_by_secret_and_destination() -> None:
    samples = exported(FIXTURES)

    assert series(samples, "amp_microbox_secret_violations_total") == {
        labels(secret=VIOLATED_NAME, destination="example.net"): 1,
    }


def test_first_seen_hosts_count_each_destination_once_across_the_history(tmp_path: Path) -> None:
    # The limit run (oldest) brings 4 hosts; the egress run adds 5 (including the secret
    # violation's example.net); the agent-failed run only repeats known ones.
    assert series(exported(FIXTURES), "amp_microbox_first_seen_hosts_total") == {labels(): 9}

    oldest = "20261219T193214Z-b85fa8c258ae9afd"
    for suffix in (".jsonl", ".summary.json"):
        shutil.copy(FIXTURES / f"{oldest}{suffix}", tmp_path)
    assert series(exported(tmp_path), "amp_microbox_first_seen_hosts_total") == {labels(): 4}


def test_runs_are_counted_by_exit_status() -> None:
    runs = series(exported(FIXTURES), "amp_microbox_runs_total")

    assert {dict(k)["status"]: v for k, v in runs.items() if v} == {
        "succeeded": 1,
        "agent_failed": 1,
        "limit_reached": 1,
        "preflight_failed": 1,
        "image_rejected": 1,
    }
    assert runs[labels(status="internal_error")] == 0


def test_every_status_of_a_run_has_a_series_from_the_start() -> None:
    # A run's statuses as docs/run-interface.md lists them; "(other)" would hide them.
    runs = series(exported(FIXTURES), "amp_microbox_runs_total")

    assert {status.name.lower() for status in RunStatus} <= {dict(k)["status"] for k in runs}


def test_run_duration_is_a_histogram_by_exit_status() -> None:
    samples = exported(FIXTURES)

    assert series(samples, "amp_microbox_run_duration_seconds_count") == {
        labels(status="succeeded"): 1,
        labels(status="agent_failed"): 1,
        labels(status="limit_reached"): 1,
        labels(status="preflight_failed"): 1,
        labels(status="image_rejected"): 1,
    }
    assert series(samples, "amp_microbox_run_duration_seconds_sum")[
        labels(status="limit_reached")
    ] == pytest.approx(0.425)
    buckets = series(samples, "amp_microbox_run_duration_seconds_bucket")
    assert buckets[labels(status="limit_reached", le="0.1")] == 0
    assert buckets[labels(status="limit_reached", le="1.0")] == 1


def store_with(tmp_path: Path, run_id: str, events: bytes | None, summary: bytes | None) -> Path:
    if events is not None:
        (tmp_path / f"{run_id}.jsonl").write_bytes(events)
    if summary is not None:
        (tmp_path / f"{run_id}.summary.json").write_bytes(summary)
    return tmp_path


EGRESS_RUN = "20261219T193214Z-c2a603e947f80a03"


def real(suffix: str) -> bytes:
    return (FIXTURES / f"{EGRESS_RUN}{suffix}").read_bytes()


def test_a_run_of_an_unknown_schema_version_is_counted_as_a_parse_error_and_nothing_else(
    tmp_path: Path,
) -> None:
    events = real(".jsonl").replace(b'"schema_version":1', b'"schema_version":2')
    samples = exported(store_with(tmp_path, EGRESS_RUN, events, real(".summary.json")))

    errors = series(samples, "amp_exporter_parse_errors_total")
    assert errors[labels(reason="unknown_schema_version")] == 1
    assert sum(errors.values()) == 1
    assert series(samples, "amp_microbox_denials_total") == {}
    assert sum(series(samples, "amp_microbox_runs_total").values()) == 0
    assert series(samples, "amp_microbox_first_seen_hosts_total") == {labels(): 0}
    assert series(samples, "amp_exporter_accepted_schema_version") == {
        labels(schema_version="1"): 1
    }


@pytest.mark.parametrize(
    ("run_id", "events", "summary", "reason"),
    [
        ("20261219T000000Z-0000000000000000", real(".jsonl"), None, "run_id_mismatch"),
        (
            EGRESS_RUN,
            real(".jsonl"),
            real(".summary.json").replace(b'"exit_code":0', b'"exit_code":7'),
            "summary_mismatch",
        ),
        (EGRESS_RUN, b"not json\n", None, "malformed"),
    ],
    ids=["stored-under-another-id", "summary-disagrees", "malformed"],
)
def test_inconsistent_runs_are_rejected_with_their_reason(
    tmp_path: Path, run_id: str, events: bytes, summary: bytes | None, reason: str
) -> None:
    samples = exported(store_with(tmp_path, run_id, events, summary))

    assert series(samples, "amp_exporter_parse_errors_total")[labels(reason=reason)] == 1
    assert sum(series(samples, "amp_microbox_runs_total").values()) == 0


def test_a_run_without_an_event_file_counts_its_summary_status(tmp_path: Path) -> None:
    samples = exported(store_with(tmp_path, EGRESS_RUN, None, real(".summary.json")))

    assert series(samples, "amp_microbox_runs_total")[labels(status="succeeded")] == 1
    assert series(samples, "amp_microbox_run_duration_seconds_count") == {}


def test_an_oversized_event_file_is_rejected_unread(tmp_path: Path) -> None:
    store_with(tmp_path, EGRESS_RUN, real(".jsonl"), None)
    collector = RunHistoryCollector(FilesystemRunStore(tmp_path, max_events_bytes=100))
    collector.refresh()

    samples = scrape(collector)

    assert series(samples, "amp_exporter_parse_errors_total")[labels(reason="too_large")] == 1


def test_symbolic_links_and_other_names_in_the_store_are_ignored(tmp_path: Path) -> None:
    (tmp_path / f"{EGRESS_RUN}.jsonl").symlink_to(FIXTURES / f"{EGRESS_RUN}.jsonl")
    (tmp_path / "notes.jsonl").write_bytes(real(".jsonl"))
    (tmp_path / "README.md").write_text("not a run")

    samples = exported(tmp_path)

    assert sum(series(samples, "amp_exporter_parse_errors_total").values()) == 0
    assert series(samples, "amp_microbox_denials_total") == {}


def run_with_denials(run_id: str, destinations: list[str], secret: str = "") -> bytes:
    """An event file shaped like the real ones: dns denials, an optional violation, run_finished."""
    envelope = {"schema_version": 1, "run_id": run_id, "ts": "2026-12-19T19:32:14.378Z"}
    records: list[dict[str, object]] = [
        {
            **envelope,
            "type": "denial",
            "kind": "dns",
            "destination": d,
            "observed_at": "2026-12-01T22:06:13.037122Z",
        }
        for d in destinations
    ]
    if secret:
        records.append(
            {
                **envelope,
                "type": "secret_violation",
                "secret": secret,
                "destination": "example.net",
                "observed_at": "2026-12-02T10:13:07.524797Z",
            }
        )
    records.append(
        {
            **envelope,
            "type": "run_finished",
            "status": "succeeded",
            "exit_code": 0,
            "duration_ms": 85,
            "denials": {"dns": len(destinations), "tcp": 0, "secret_violation": 1 if secret else 0},
        }
    )
    return "".join(json.dumps(r) + "\n" for r in records).encode()


def test_destination_labels_are_bounded_and_the_rest_share_other(tmp_path: Path) -> None:
    exfil = [f"chunk{i:04d}.exfil.example.net" for i in range(1000)]
    store_with(
        tmp_path,
        "20261219T100000Z-0000000000000001",
        run_with_denials("20261219T100000Z-0000000000000001", ["example.com", "example.org"]),
        None,
    )
    store_with(
        tmp_path,
        "20261219T110000Z-0000000000000002",
        run_with_denials("20261219T110000Z-0000000000000002", ["example.com", *exfil]),
        None,
    )
    collector = RunHistoryCollector(FilesystemRunStore(tmp_path), LabelLimits(destinations=3))
    collector.refresh()

    samples = scrape(collector)

    assert series(samples, "amp_microbox_denials_total") == {
        labels(destination="example.com", kind="dns"): 2,
        labels(destination="example.org", kind="dns"): 1,
        labels(destination="chunk0000.exfil.example.net", kind="dns"): 1,
        labels(destination="(other)", kind="dns"): 999,
    }
    assert (
        series(samples, "amp_exporter_label_values_folded_total")[labels(label="destination")]
        == 999
    )
    assert series(samples, "amp_microbox_first_seen_hosts_total") == {labels(): 1002}


@pytest.mark.parametrize(
    "destination",
    [
        'evil"} 1\namp_microbox_runs_total{status="succeeded"',
        "EXAMPLE.COM\u212a",
        "a" * 300 + ".example.com",
        "fe80::1%eth0",
        "with space.example.com",
        "../../etc",
    ],
    ids=["exposition-injection", "non-ascii", "too-long", "scoped-ipv6", "space", "path"],
)
def test_destinations_of_the_wrong_shape_share_one_invalid_label(
    tmp_path: Path, destination: str
) -> None:
    run_id = "20261219T100000Z-0000000000000001"
    samples = exported(store_with(tmp_path, run_id, run_with_denials(run_id, [destination]), None))

    assert series(samples, "amp_microbox_denials_total") == {
        labels(destination="(invalid)", kind="dns"): 1
    }


def test_destinations_are_normalized_before_they_become_labels(tmp_path: Path) -> None:
    run_id = "20261219T100000Z-0000000000000001"
    data = run_with_denials(run_id, ["Example.COM.", "example.com", "2001:DB8:0:0::1"])
    samples = exported(store_with(tmp_path, run_id, data, None))

    assert series(samples, "amp_microbox_denials_total") == {
        labels(destination="example.com", kind="dns"): 2,
        labels(destination="2001:db8::1", kind="dns"): 1,
    }


def test_secret_names_of_the_wrong_shape_share_one_invalid_label(tmp_path: Path) -> None:
    run_id = "20261219T100000Z-0000000000000001"
    data = run_with_denials(run_id, [], secret=NOT_A_NAME)
    samples = exported(store_with(tmp_path, run_id, data, None))

    assert series(samples, "amp_microbox_secret_violations_total") == {
        labels(secret=INVALID, destination="example.net"): 1
    }


def test_a_store_that_cannot_be_listed_keeps_the_last_metrics_and_is_counted(
    tmp_path: Path,
) -> None:
    store = tmp_path / "runs"
    store.mkdir()
    shutil.copy(FIXTURES / f"{EGRESS_RUN}.jsonl", store)
    collector = RunHistoryCollector(FilesystemRunStore(store))
    collector.refresh()
    shutil.rmtree(store)

    collector.refresh()
    samples = scrape(collector)

    assert series(samples, "amp_microbox_runs_total")[labels(status="succeeded")] == 1
    assert series(samples, "amp_exporter_refresh_errors_total") == {labels(): 1}
