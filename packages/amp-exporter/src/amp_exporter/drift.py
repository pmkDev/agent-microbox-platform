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

PII detection rate is not a signal yet: the PII service counts detections in total, not
per run (docs/limits.md).
"""

import math
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

SIGNALS = ("denied_hosts", "first_seen_hosts", "duration_seconds")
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
    """One run's drift signals."""

    run_id: str
    values: dict[str, float]


class ScenarioHistory:
    """One scenario's runs, oldest first: the newest and the ``window`` runs before it."""

    def __init__(self, window: int) -> None:
        self._seen: set[str] = set()
        self._runs: deque[RunSignals] = deque(maxlen=window + 1)

    def add(
        self, run_id: str, *, denied: Iterable[str], reached: Iterable[str], seconds: float
    ) -> None:
        """Add the next run: its denied destinations, every destination it tried, its duration.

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
        self._runs.append(RunSignals(run_id, values))

    @property
    def latest(self) -> RunSignals | None:
        return self._runs[-1] if self._runs else None

    @property
    def baseline_runs(self) -> int:
        return max(len(self._runs) - 1, 0)

    def baseline(self, signal: str) -> Statistics | None:
        """Statistics of ``signal`` over the runs before the newest, or None if there are none."""
        return statistics([run.values[signal] for run in list(self._runs)[:-1]])
