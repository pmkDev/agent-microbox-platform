"""Per-scenario drift baselines over the last N runs (ADR-0007).

Prometheus ranges are time-based, and AMP's platform is often off: a calendar window holds
too few runs, or none. So the baseline is counted in runs, here, where the stored history
is: for each scenario, the newest run's signals and statistics over the up to N runs
before it. Prometheus compares the two (``deploy/charts/amp-monitoring/rules/drift.yaml``)
with instant queries only, so its alerts do not depend on how much time passed between
runs, and a restarted Prometheus loses nothing: the exporter recomputes everything from
the stored runs on every refresh.

Signals per run:

- ``denied_hosts``: distinct destinations the runtime denied.
- ``first_seen_hosts``: distinct destinations (denied, allowed or of a secret violation)
  that no earlier run of the same scenario reached, over the whole stored history. A
  scenario's first run has no earlier run to compare with and counts 0; otherwise every
  young baseline would hold a run full of "new" hosts.
- ``duration_seconds``: from ``run_finished``.
- ``pii_detection_rate``: PII values the PII service detected per model request of the run
  (the ``pii`` counts in AMP's run metadata). Only runs whose model calls went through the
  PII service have it: a run without one has no rate, and is not part of the rate's
  baseline, which therefore can hold fewer runs than the others' (``signal_runs``).
"""

import math
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

SIGNALS = ("denied_hosts", "first_seen_hosts", "duration_seconds", "pii_detection_rate")
DEFAULT_BASELINE_RUNS = 50


@dataclass(frozen=True)
class Statistics:
    """Mean, population standard deviation, minimum and maximum of a baseline."""

    runs: int
    mean: float
    stddev: float
    min: float
    max: float


def statistics(values: Sequence[float]) -> Statistics | None:
    """The statistics of ``values``, or None for no values."""
    if not values:
        return None
    mean = math.fsum(values) / len(values)
    variance = math.fsum((v - mean) ** 2 for v in values) / len(values)
    return Statistics(len(values), mean, math.sqrt(variance), min(values), max(values))


@dataclass(frozen=True)
class RunSignals:
    """One run's drift signals: those it has (``pii_detection_rate`` only with model calls)."""

    run_id: str
    values: dict[str, float]


class ScenarioHistory:
    """One scenario's runs, oldest first: the newest and the ``window`` runs before it."""

    def __init__(self, window: int) -> None:
        self._seen: set[str] = set()
        self._runs: deque[RunSignals] = deque(maxlen=window + 1)

    def add(
        self,
        run_id: str,
        *,
        denied: Iterable[str],
        reached: Iterable[str],
        seconds: float,
        pii_rate: float | None = None,
    ) -> None:
        """Add the next run: its denied destinations, every destination it tried, its
        duration, and its PII detection rate if its model calls went through the PII service.

        Destinations must already be normalized (``labels.sanitize_destination``).
        """
        hosts = set(reached)
        first_seen = hosts - self._seen if self._runs else set[str]()
        self._seen |= hosts
        values = {
            "denied_hosts": float(len(set(denied))),
            "first_seen_hosts": float(len(first_seen)),
            "duration_seconds": seconds,
        }
        if pii_rate is not None:
            values["pii_detection_rate"] = pii_rate
        self._runs.append(RunSignals(run_id, values))

    @property
    def latest(self) -> RunSignals | None:
        return self._runs[-1] if self._runs else None

    @property
    def baseline_runs(self) -> int:
        return max(len(self._runs) - 1, 0)

    def signal_runs(self, signal: str) -> int:
        """Runs in the baseline that have ``signal``."""
        return sum(signal in run.values for run in list(self._runs)[:-1])

    def baseline(self, signal: str) -> Statistics | None:
        """Statistics of ``signal`` over the runs before the newest that have it, or None."""
        return statistics(
            [run.values[signal] for run in list(self._runs)[:-1] if signal in run.values]
        )
