"""Metrics computed from the stored run history.

:class:`RunHistoryCollector` reads every stored run on :meth:`~RunHistoryCollector.refresh`
and serves the result on each scrape. The metrics are recomputed from the whole history each
time, so reading a run twice never counts it twice, and counters only grow because stored
runs are only added. A run that has not ended (its agent has, its checks have not) counts
under no status yet, because that can still change.

A run whose event file, summary or run metadata is rejected by the parser contributes
nothing but one ``amp_exporter_parse_errors_total`` sample: its other records are not
guessed at.

Runs with a scenario (AMP's run metadata) also feed the drift baselines (:mod:`drift`),
except those that somebody ended: how long they took says nothing about the agent.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
    Metric,
)
from prometheus_client.registry import Collector

from amp_exporter.drift import DEFAULT_BASELINE_RUNS, SIGNALS, ScenarioHistory
from amp_exporter.events import (
    ACCEPTED_SCHEMA_VERSIONS,
    EventFile,
    PiiCounts,
    RejectedFileError,
    RejectReason,
    parse_event_file,
    parse_run_metadata,
    parse_run_summary,
)
from amp_exporter.labels import OTHER, BoundedLabel, sanitize_destination, sanitize_secret
from amp_exporter.store import FileTooLargeError, RunStore

#: What only AMP's run metadata says of a run: it goes on, or somebody ended it.
RUNNING = "running"
ENDED_BY_SOMEBODY = ("stopped", "killed")
# agent-microbox's run statuses (docs/configuration.md, `microbox run`), and AMP's own.
# Others are "(other)".
STATUSES = (
    "succeeded",
    "policy_rejected",
    "preflight_failed",
    "hook_blocked",
    "agent_failed",
    "limit_reached",
    "patch_rejected",
    "image_rejected",
    "login_state_found",
    "toolchain_rejected",
    "packages_rejected",
    "internal_error",
    *ENDED_BY_SOMEBODY,
)
DENIAL_KINDS = ("dns", "tcp")
# Seconds; a run has 30 minutes by default and 60 at most, agent-microbox's setup 10 minutes.
DURATION_BUCKETS = (
    *(0.1, 1.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1200.0, 1800.0, 2400.0),
    *(3600.0, 4200.0),
)


@dataclass(frozen=True)
class LabelLimits:
    """How many distinct values each untrusted label may take before ``(other)``."""

    destinations: int = 200
    secrets: int = 20
    scenarios: int = 50


@dataclass(frozen=True)
class _Run:
    run_id: str
    events: EventFile | None
    status: str | None
    duration_ms: int | None
    scenario: str | None
    pii: PiiCounts | None = None


class RunHistoryCollector(Collector):
    """A Prometheus collector over a :class:`RunStore`."""

    def __init__(
        self,
        store: RunStore,
        limits: LabelLimits | None = None,
        *,
        baseline_runs: int = DEFAULT_BASELINE_RUNS,
    ) -> None:
        self._store = store
        self._limits = limits or LabelLimits()
        self._baseline_runs = baseline_runs
        self._snapshot: list[Metric] = []
        self._refresh_errors = 0

    def refresh(self) -> None:
        """Read the whole stored history again. Keeps the last result if the store fails."""
        try:
            run_ids = sorted(self._store.run_ids())
        except OSError:
            self._refresh_errors += 1
            return
        history = _History(self._limits, self._baseline_runs)
        for run_id in run_ids:
            try:
                history.add(self._load(run_id))
            except RejectedFileError as rejected:
                history.rejected[rejected.reason] += 1
        self._snapshot = history.families()

    def collect(self) -> Iterable[Metric]:
        yield from self._snapshot
        errors = CounterMetricFamily(
            "amp_exporter_refresh_errors", "Refreshes that could not list the run store."
        )
        errors.add_metric([], self._refresh_errors)
        yield errors

    def _load(self, run_id: str) -> _Run:
        events_data = _read(self._store.read_events, run_id)
        summary_data = _read(self._store.read_summary, run_id)
        metadata_data = _read(self._store.read_metadata, run_id)
        events = parse_event_file(events_data) if events_data is not None else None
        summary = parse_run_summary(summary_data) if summary_data is not None else None
        metadata = parse_run_metadata(metadata_data) if metadata_data is not None else None
        for parsed in (events, summary, metadata):
            if parsed is not None and parsed.run_id != run_id:
                raise RejectedFileError(RejectReason.RUN_ID_MISMATCH, "stored under another id")
        finished = events.finished if events is not None else None
        if (
            finished is not None
            and summary is not None
            and (finished.status, finished.exit_code) != (summary.status, summary.exit_code)
        ):
            raise RejectedFileError(
                RejectReason.SUMMARY_MISMATCH, "summary and run_finished disagree"
            )
        status = finished.status if finished else summary.status if summary else None
        if metadata is not None and metadata.status is not None:
            status = None if metadata.status == RUNNING else metadata.status
        duration = finished.duration_ms if finished else None
        scenario = metadata.scenario if metadata is not None else None
        pii = metadata.pii if metadata is not None else None
        return _Run(run_id, events, status, duration, scenario, pii)


def _read(read: Callable[[str], bytes | None], run_id: str) -> bytes | None:
    try:
        return read(run_id)
    except FileTooLargeError as error:
        raise RejectedFileError(RejectReason.TOO_LARGE, str(error)) from None
    except OSError as error:
        raise RejectedFileError(RejectReason.UNREADABLE, type(error).__name__) from None


class _History:
    """Aggregates over the accepted runs, in the order they are added."""

    def __init__(self, limits: LabelLimits, baseline_runs: int) -> None:
        self.rejected: Counter[RejectReason] = Counter()
        self._destinations = BoundedLabel(limits.destinations)
        self._secrets = BoundedLabel(limits.secrets)
        self._scenarios = BoundedLabel(limits.scenarios)
        self._baseline_runs = baseline_runs
        self._drift: dict[str, ScenarioHistory] = {}
        self._denials: Counter[tuple[str, str]] = Counter()
        self._violations: Counter[tuple[str, str]] = Counter()
        self._statuses: Counter[str] = Counter()
        self._durations: dict[str, list[float]] = {}
        self._seen_hosts: set[str] = set()

    def add(self, run: _Run) -> None:
        if run.status is not None:
            status = run.status if run.status in STATUSES else OTHER
            self._statuses[status] += 1
            if run.duration_ms is not None:
                self._durations.setdefault(status, []).append(run.duration_ms / 1000)
        if run.events is None:
            return
        events = run.events
        for denial in events.denials:
            self._denials[self._destination(denial.destination), denial.kind] += 1
        for violation in events.secret_violations:
            secret = self._secrets.admit(sanitize_secret(violation.secret))
            self._violations[secret, self._destination(violation.destination)] += 1
        hosts = [d.destination for d in events.denials]
        hosts += events.egress_allowed
        hosts += [v.destination for v in events.secret_violations]
        # Counted before folding into "(other)", so it stays exact past the label limit.
        reached = {sanitize_destination(host) for host in hosts}
        self._seen_hosts.update(reached)
        by_itself = run.status is not None and run.status not in ENDED_BY_SOMEBODY
        if run.scenario is not None and events.finished is not None and by_itself:
            # Scenarios past the label limit share no baseline: "(other)" mixes them.
            scenario = self._scenarios.admit(run.scenario)
            if scenario != OTHER:
                self._drift.setdefault(scenario, ScenarioHistory(self._baseline_runs)).add(
                    run.run_id,
                    denied=(sanitize_destination(d.destination) for d in events.denials),
                    reached=reached,
                    seconds=events.finished.duration_ms / 1000,
                    pii_rate=None
                    if run.pii is None
                    else run.pii.detections / run.pii.model_requests,
                )

    def _destination(self, raw: str) -> str:
        return self._destinations.admit(sanitize_destination(raw))

    def families(self) -> list[Metric]:
        denials = CounterMetricFamily(
            "amp_microbox_denials",
            "Denied DNS queries and connections, by destination and kind.",
            labels=["destination", "kind"],
        )
        for (destination, kind), count in self._denials.items():
            denials.add_metric([destination, kind], count)

        violations = CounterMetricFamily(
            "amp_microbox_secret_violations",
            "Placeholders sent to a host their secret is not bound to, blocked by the runtime.",
            labels=["secret", "destination"],
        )
        for (secret, destination), count in self._violations.items():
            violations.add_metric([secret, destination], count)

        first_seen = CounterMetricFamily(
            "amp_microbox_first_seen_hosts",
            "Destinations seen for the first time in the stored history.",
        )
        first_seen.add_metric([], len(self._seen_hosts))

        runs = CounterMetricFamily(
            "amp_microbox_runs", "Stored runs, by exit status.", labels=["status"]
        )
        for status in (*STATUSES, OTHER):
            runs.add_metric([status], self._statuses[status])

        duration = HistogramMetricFamily(
            "amp_microbox_run_duration_seconds",
            "Run duration from run_finished, by exit status.",
            labels=["status"],
        )
        for status, seconds in self._durations.items():
            buckets = [(_le(b), sum(s <= b for s in seconds)) for b in DURATION_BUCKETS]
            buckets.append(("+Inf", len(seconds)))
            duration.add_metric([status], buckets, sum(seconds))

        errors = CounterMetricFamily(
            "amp_exporter_parse_errors",
            "Stored runs rejected by the parser, by reason.",
            labels=["reason"],
        )
        for reason in RejectReason:
            errors.add_metric([reason.value], self.rejected[reason])

        folded = CounterMetricFamily(
            "amp_exporter_label_values_folded",
            "Label values counted as (other) because their label reached its limit.",
            labels=["label"],
        )
        folded.add_metric(["destination"], self._destinations.folded)
        folded.add_metric(["secret"], self._secrets.folded)
        folded.add_metric(["scenario"], self._scenarios.folded)

        accepted = GaugeMetricFamily(
            "amp_exporter_accepted_schema_version",
            "Event schema versions the parser accepts.",
            labels=["schema_version"],
        )
        for version in sorted(ACCEPTED_SCHEMA_VERSIONS):
            accepted.add_metric([str(version)], 1)

        return [
            denials,
            violations,
            first_seen,
            runs,
            duration,
            errors,
            folded,
            accepted,
            *self._drift_families(),
        ]

    def _drift_families(self) -> list[Metric]:
        baseline_runs = GaugeMetricFamily(
            "amp_drift_baseline_runs",
            f"Runs in the scenario's drift baseline: the up to {self._baseline_runs} runs "
            "before its newest.",
            labels=["scenario"],
        )
        signal_runs = GaugeMetricFamily(
            "amp_drift_baseline_signal_runs",
            "Runs in the scenario's drift baseline that have the signal: all of them, but "
            "for pii_detection_rate only those whose model calls went through the PII service.",
            labels=["scenario", "signal"],
        )
        latest = GaugeMetricFamily(
            "amp_drift_latest",
            "The scenario's newest run's drift signal.",
            labels=["scenario", "signal", "run_id"],
        )
        stats = {
            name: GaugeMetricFamily(
                f"amp_drift_baseline_{name}",
                f"{text} of the drift signal over the scenario's baseline runs.",
                labels=["scenario", "signal"],
            )
            for name, text in (
                ("mean", "Mean"),
                ("stddev", "Population standard deviation"),
                ("min", "Minimum"),
                ("max", "Maximum"),
            )
        }
        for scenario, history in self._drift.items():
            newest = history.latest
            if newest is None:
                continue
            baseline_runs.add_metric([scenario], history.baseline_runs)
            for signal in SIGNALS:
                signal_runs.add_metric([scenario, signal], history.signal_runs(signal))
                if signal in newest.values:
                    latest.add_metric([scenario, signal, newest.run_id], newest.values[signal])
                baseline = history.baseline(signal)
                if baseline is None:
                    continue
                stats["mean"].add_metric([scenario, signal], baseline.mean)
                stats["stddev"].add_metric([scenario, signal], baseline.stddev)
                stats["min"].add_metric([scenario, signal], baseline.min)
                stats["max"].add_metric([scenario, signal], baseline.max)
        return [baseline_runs, signal_runs, latest, *stats.values()]


def _le(bound: float) -> str:
    return repr(bound)
