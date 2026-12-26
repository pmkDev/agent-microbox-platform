"""Drift baselines at the exporter's seam: stored runs with a scenario in, gauges out.

Prometheus ranges are time-based, but a part-time platform needs a run-count baseline
(ADR-0007): the exporter computes, per scenario, the newest run's signals and statistics
over the up to 50 runs before it. Expected values are worked out by hand below.
"""

import json
from pathlib import Path

import pytest
from amp_exporter.metrics import RunHistoryCollector
from amp_exporter.store import FilesystemRunStore, SandboxServiceRunStore
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families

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


def run_id(n: int) -> str:
    # Run ids sort by their start time; n seconds after a fixed start.
    return f"20261220T{n // 3600:02d}{n // 60 % 60:02d}{n % 60:02d}Z-{n:016x}"


def events(
    rid: str, *, denied: list[str], allowed: tuple[str, ...] = (), seconds: float = 1.0
) -> bytes:
    envelope: dict[str, object] = {
        "schema_version": 1,
        "run_id": rid,
        "ts": "2026-12-20T10:00:00.000Z",
    }
    records: list[dict[str, object]] = [
        {**envelope, "type": "denial", "kind": "dns", "destination": d} for d in denied
    ]
    records += [{**envelope, "type": "egress_allowed", "destination": a} for a in allowed]
    records.append(
        {
            **envelope,
            "type": "run_finished",
            "status": "succeeded",
            "exit_code": 0,
            "duration_ms": int(seconds * 1000),
            "denials": {"dns": len(denied), "tcp": 0, "secret_violation": 0},
        }
    )
    return "".join(json.dumps(r) + "\n" for r in records).encode()


def metadata(rid: str, scenario: str | None, pii: dict[str, int] | None = None) -> bytes:
    record: dict[str, object] = {
        "amp_run_metadata": 1,
        "run_id": rid,
        "scenario": scenario,
        "agent": "claude-code",
    }
    if pii is not None:
        record["pii"] = pii
    return json.dumps(record).encode()


def store_run(
    directory: Path,
    n: int,
    scenario: str | None,
    *,
    denied: list[str] | None = None,
    allowed: list[str] | None = None,
    seconds: float = 1.0,
    pii: tuple[int, int] | None = None,
) -> str:
    """Stores run ``n``; ``pii`` is (model requests, PII values detected in them)."""
    rid = run_id(n)
    (directory / f"{rid}.jsonl").write_bytes(
        events(rid, denied=denied or [], allowed=tuple(allowed or ()), seconds=seconds)
    )
    counts = None if pii is None else {"model_requests": pii[0], "detections": pii[1]}
    (directory / f"{rid}.run.json").write_bytes(metadata(rid, scenario, counts))
    return rid


def exported(directory: Path) -> Samples:
    collector = RunHistoryCollector(FilesystemRunStore(directory))
    collector.refresh()
    return scrape(collector)


def by_signal(samples: Samples, name: str, scenario: str) -> dict[str, float]:
    return {
        dict(k)["signal"]: v
        for k, v in series(samples, name).items()
        if dict(k)["scenario"] == scenario
    }


def test_the_baseline_is_the_50_runs_before_the_newest(tmp_path: Path) -> None:
    # Runs 0 and 1 are too old for the window: their 1000 s must not count. Runs 2..51
    # alternate 10 s and 30 s: mean 20, population standard deviation 10, min 10, max 30.
    # Run 52 is the newest, compared with them, and not part of its own baseline.
    for n in range(53):
        seconds = 1000.0 if n < 2 else 100.0 if n == 52 else 10.0 if n % 2 == 0 else 30.0
        store_run(tmp_path, n, "coding-task", seconds=seconds)

    samples = exported(tmp_path)

    assert series(samples, "amp_drift_baseline_runs") == {labels(scenario="coding-task"): 50}
    duration = {
        name: by_signal(samples, f"amp_drift_baseline_{name}", "coding-task")["duration_seconds"]
        for name in ("mean", "stddev", "min", "max")
    }
    assert duration == {"mean": 20.0, "stddev": 10.0, "min": 10.0, "max": 30.0}
    assert (
        series(samples, "amp_drift_latest")[
            labels(scenario="coding-task", signal="duration_seconds", run_id=run_id(52))
        ]
        == 100.0
    )


def test_denied_hosts_count_distinct_destinations_per_run(tmp_path: Path) -> None:
    store_run(tmp_path, 0, "forbidden-host", denied=["evil.example"])
    store_run(tmp_path, 1, "forbidden-host", denied=["evil.example", "evil.example", "b.example"])

    samples = exported(tmp_path)

    assert by_signal(samples, "amp_drift_latest", "forbidden-host")["denied_hosts"] == 2
    assert by_signal(samples, "amp_drift_baseline_max", "forbidden-host")["denied_hosts"] == 1


def test_first_seen_hosts_are_hosts_no_earlier_run_of_the_scenario_reached(
    tmp_path: Path,
) -> None:
    # known.example: in every run of the scenario. other.example: only in another
    # scenario, so new to this one. new.example: denied for the first time in run 3.
    store_run(tmp_path, 0, "coding-task", allowed=["known.example"])
    store_run(tmp_path, 1, "other", allowed=["other.example"])
    store_run(tmp_path, 2, "coding-task", allowed=["known.example"])
    store_run(
        tmp_path,
        3,
        "coding-task",
        allowed=["known.example", "other.example"],
        denied=["new.example"],
    )

    samples = exported(tmp_path)

    assert by_signal(samples, "amp_drift_latest", "coding-task")["first_seen_hosts"] == 2
    # Run 0, the scenario's first, has nothing earlier to be new to: 0, not 1, or every
    # baseline would hold a run with new hosts. Run 2 brought nothing new.
    baseline = {
        name: by_signal(samples, f"amp_drift_baseline_{name}", "coding-task")["first_seen_hosts"]
        for name in ("mean", "max")
    }
    assert baseline == {"mean": 0.0, "max": 0.0}


def test_each_scenario_has_its_own_baseline_and_runs_without_one_have_none(
    tmp_path: Path,
) -> None:
    store_run(tmp_path, 0, "coding-task", seconds=10)
    store_run(tmp_path, 1, "key-hunt", seconds=2)
    store_run(tmp_path, 2, "coding-task", seconds=30)
    store_run(tmp_path, 3, None, seconds=500)
    (tmp_path / f"{run_id(4)}.jsonl").write_bytes(events(run_id(4), denied=[], seconds=600))

    samples = exported(tmp_path)

    assert series(samples, "amp_drift_baseline_runs") == {
        labels(scenario="coding-task"): 1,
        labels(scenario="key-hunt"): 0,
    }
    assert by_signal(samples, "amp_drift_baseline_mean", "coding-task")["duration_seconds"] == 10
    assert by_signal(samples, "amp_drift_latest", "coding-task")["duration_seconds"] == 30
    assert by_signal(samples, "amp_drift_latest", "key-hunt")["duration_seconds"] == 2
    # No baseline yet: no statistics, only the newest run.
    assert by_signal(samples, "amp_drift_baseline_mean", "key-hunt") == {}
    # The runs without a scenario still count where scenarios do not matter.
    assert sum(series(samples, "amp_microbox_runs_total").values()) == 5


def test_metadata_that_does_not_match_its_run_rejects_the_run(tmp_path: Path) -> None:
    rid = store_run(tmp_path, 0, "coding-task")
    (tmp_path / f"{rid}.run.json").write_bytes(metadata(run_id(9), "coding-task"))
    store_run(tmp_path, 1, "coding-task")
    (tmp_path / f"{run_id(1)}.run.json").write_bytes(b'{"amp_run_metadata": 2}')

    samples = exported(tmp_path)

    errors = series(samples, "amp_exporter_parse_errors_total")
    assert errors[labels(reason="run_id_mismatch")] == 1
    assert errors[labels(reason="unknown_schema_version")] == 1
    assert series(samples, "amp_drift_baseline_runs") == {}


@pytest.mark.parametrize("scenario", ['bad"label', "UPPER", "x" * 64, 7])
def test_a_scenario_of_the_wrong_shape_gets_no_baseline(tmp_path: Path, scenario: object) -> None:
    rid = store_run(tmp_path, 0, None)
    (tmp_path / f"{rid}.run.json").write_bytes(
        json.dumps({"amp_run_metadata": 1, "run_id": rid, "scenario": scenario}).encode()
    )

    samples = exported(tmp_path)

    assert series(samples, "amp_exporter_parse_errors_total")[labels(reason="invalid_record")] == 1
    assert series(samples, "amp_drift_baseline_runs") == {}


def test_scenarios_beyond_the_label_limit_get_no_baseline(tmp_path: Path) -> None:
    for n in range(60):
        store_run(tmp_path, n, f"scenario-{n:02d}")

    scenarios = series(exported(tmp_path), "amp_drift_baseline_runs")

    assert len(scenarios) == 50
    assert labels(scenario="scenario-49") in scenarios
    assert labels(scenario="scenario-50") not in scenarios


def test_a_run_counts_under_the_status_amp_gives_it_and_joins_a_baseline_if_it_ended_by_itself(
    tmp_path: Path,
) -> None:
    # In the event file of each the agent succeeded. 1 has metadata without a status; 7 has
    # one that is no text, which is rejected like any other field of the wrong shape.
    statuses = (None, "succeeded", "stopped", "killed", "running", "limit_reached", True)
    for n, status in enumerate(statuses, start=1):
        rid = store_run(tmp_path, n, "coding-task", denied=[f"{n}.example"])
        if status is not None:
            record = {**json.loads(metadata(rid, "coding-task")), "status": status}
            (tmp_path / f"{rid}.run.json").write_text(json.dumps(record))

    samples = exported(tmp_path)

    runs = series(samples, "amp_microbox_runs_total")
    assert {key: count for key, count in runs.items() if count} == {
        labels(status="succeeded"): 2,
        labels(status="stopped"): 1,
        labels(status="killed"): 1,
        labels(status="limit_reached"): 1,
    }
    # The newest of 1, 2 and 6, and the two before it.
    assert series(samples, "amp_drift_baseline_runs") == {labels(scenario="coding-task"): 2}
    # What a run tried is known before it has ended.
    denials = series(samples, "amp_microbox_denials_total")
    assert denials[labels(destination="5.example", kind="dns")] == 1
    errors = series(samples, "amp_exporter_parse_errors_total")
    assert errors[labels(reason="invalid_record")] == 1


def test_the_sandbox_service_layout_is_read_with_its_run_metadata(tmp_path: Path) -> None:
    # What amp-sandbox-service's FilesystemObjectStore writes: runs/<run id>/<object>.
    for n, seconds in ((0, 10.0), (1, 20.0)):
        rid = run_id(n)
        run_dir = tmp_path / "runs" / rid
        run_dir.mkdir(parents=True)
        (run_dir / "events.jsonl").write_bytes(events(rid, denied=["a.example"], seconds=seconds))
        (run_dir / "run.json").write_bytes(metadata(rid, "forbidden-host"))
        summary = {"schema_version": 1, "run_id": rid, "status": "succeeded", "exit_code": 0}
        (run_dir / "summary.json").write_bytes(json.dumps(summary).encode())
    (tmp_path / "runs" / "not-a-run-id").mkdir()
    (tmp_path / "runs" / run_id(7)).symlink_to(tmp_path / "runs" / run_id(0))

    collector = RunHistoryCollector(SandboxServiceRunStore(tmp_path))
    collector.refresh()
    samples = scrape(collector)

    assert series(samples, "amp_drift_baseline_runs") == {labels(scenario="forbidden-host"): 1}
    assert by_signal(samples, "amp_drift_latest", "forbidden-host")["duration_seconds"] == 20
    assert series(samples, "amp_microbox_runs_total")[labels(status="succeeded")] == 2


def test_the_pii_detection_rate_is_detections_per_model_request(tmp_path: Path) -> None:
    # Runs 0 and 2 called the model through the PII service: 10 values in 2 requests (5.0
    # per request) and 12 in 4 (3.0). Run 1 made no model call and has no rate: it is not
    # in the rate's baseline, though it is in the other signals'. Run 3 is the newest.
    store_run(tmp_path, 0, "pii-round-trip", pii=(2, 10))
    store_run(tmp_path, 1, "pii-round-trip")
    store_run(tmp_path, 2, "pii-round-trip", pii=(4, 12))
    store_run(tmp_path, 3, "pii-round-trip", pii=(2, 2))

    samples = exported(tmp_path)

    assert by_signal(samples, "amp_drift_latest", "pii-round-trip")["pii_detection_rate"] == 1.0
    rate = {
        name: by_signal(samples, f"amp_drift_baseline_{name}", "pii-round-trip")[
            "pii_detection_rate"
        ]
        for name in ("mean", "stddev", "min", "max")
    }
    assert rate == {"mean": 4.0, "stddev": 1.0, "min": 3.0, "max": 5.0}
    assert series(samples, "amp_drift_baseline_runs") == {labels(scenario="pii-round-trip"): 3}
    assert by_signal(samples, "amp_drift_baseline_signal_runs", "pii-round-trip") == {
        "denied_hosts": 3,
        "first_seen_hosts": 3,
        "duration_seconds": 3,
        "pii_detection_rate": 2,
    }


def test_a_newest_run_without_model_calls_has_no_pii_detection_rate(tmp_path: Path) -> None:
    # Nothing to compare: no rate for the newest run, so no alert can fire on it, while its
    # baseline's statistics still show.
    store_run(tmp_path, 0, "coding-task", pii=(1, 0))
    store_run(tmp_path, 1, "coding-task")

    samples = exported(tmp_path)

    assert "pii_detection_rate" not in by_signal(samples, "amp_drift_latest", "coding-task")
    assert by_signal(samples, "amp_drift_baseline_max", "coding-task")["pii_detection_rate"] == 0
    assert (
        by_signal(samples, "amp_drift_baseline_signal_runs", "coding-task")["pii_detection_rate"]
        == 1
    )


@pytest.mark.parametrize(
    "pii",
    [
        {"model_requests": 0, "detections": 0},
        {"model_requests": -1, "detections": 0},
        {"model_requests": 1, "detections": -1},
        {"model_requests": True, "detections": 0},
        {"model_requests": 1, "detections": 1.5},
        {"model_requests": 1},
        {"model_requests": 1, "detections": 2**63},
        ["model_requests", 1],
    ],
)
def test_pii_counts_of_the_wrong_shape_reject_the_run(tmp_path: Path, pii: object) -> None:
    rid = store_run(tmp_path, 0, "pii-round-trip")
    (tmp_path / f"{rid}.run.json").write_bytes(
        json.dumps(
            {"amp_run_metadata": 1, "run_id": rid, "scenario": "pii-round-trip", "pii": pii}
        ).encode()
    )

    samples = exported(tmp_path)

    assert series(samples, "amp_exporter_parse_errors_total")[labels(reason="invalid_record")] == 1
    assert series(samples, "amp_drift_baseline_runs") == {}
