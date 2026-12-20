"""Quality drift in the real-model eval (ADR-0007, ``.github/workflows/evals.yml``).

:func:`decide` says whether a run opens or updates the quality-drift issue and posts to
Slack: the weekly scheduled run when it ends below its baseline, and a drill. A drill is a
dispatched run (``drill: true``) compared with :func:`raised_baseline`, the committed
baseline with every metric raised out of reach, so that it ends below it and proves the
issue and Slack path without waiting for a schedule. A drill that does not end below its
raised baseline has not proven anything and fails.

::

    python -m amp_eval.drift drill-baseline --output FILE [--baseline FILE]
    python -m amp_eval.drift decide --event NAME --verdict VERDICT [--drill]

``decide`` prints ``alert=true|false`` and ``drill=true|false``, as step outputs, and exits
1 with an ``::error::`` line when the drill failed.
"""

import argparse
import dataclasses
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from amp_eval.real import RealBaseline, RealBaselineError, default_real_baseline

#: Every metric of the drill's baseline. Metrics are fractions, at most 1: none reaches it.
DRILL_METRIC = 2.0
_EXIT_FAILED = 1


@dataclass(frozen=True)
class Decision:
    """Whether to alert; ``problem`` says why the run must fail instead."""

    alert: bool
    drill: bool
    problem: str | None = None


def decide(*, event: str, verdict: str, drill: bool) -> Decision:
    """Whether a run of ``event`` (a GitHub event name) with ``verdict`` (the report's,
    ``none`` without one) alerts on quality drift."""
    below = verdict == "below_baseline"
    if not drill:
        return Decision(alert=event == "schedule" and below, drill=False)
    if event != "workflow_dispatch":
        return Decision(False, True, f"a drill runs only on workflow_dispatch, not on {event}")
    if not below:
        return Decision(
            False,
            True,
            f"the drill ended with verdict {verdict}, not below_baseline: the drift path "
            "was not exercised (see the eval step's output)",
        )
    return Decision(alert=True, drill=True)


def raised_baseline(baseline: RealBaseline) -> RealBaseline:
    """``baseline`` with every metric at :data:`DRILL_METRIC`, measured on the same corpus,
    dataset, judge and models, so a run compares with it and ends below it."""
    return dataclasses.replace(baseline, metrics=dict.fromkeys(baseline.metrics, DRILL_METRIC))


def main(argv: Sequence[str], *, out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    parser = argparse.ArgumentParser(prog="python -m amp_eval.drift", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    drill = commands.add_parser("drill-baseline", help="write the drill's raised baseline")
    drill.add_argument("--output", type=Path, required=True)
    drill.add_argument(
        "--baseline", type=Path, default=None, help="the baseline to raise (default: committed)"
    )
    decision = commands.add_parser("decide", help="whether this run alerts on quality drift")
    decision.add_argument("--event", required=True, help="the GitHub event name")
    decision.add_argument("--verdict", required=True, help="the report's verdict, or none")
    decision.add_argument("--drill", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "drill-baseline":
        path: Path = args.baseline if args.baseline is not None else default_real_baseline()
        try:
            baseline = RealBaseline.from_json(path.read_text(encoding="utf-8"))
        except (OSError, RealBaselineError) as problem:
            print(f"::error title=No drill baseline::{path}: {problem}", file=err)
            return _EXIT_FAILED
        output: Path = args.output
        output.write_text(raised_baseline(baseline).to_json(), encoding="utf-8")
        return 0
    result = decide(event=args.event, verdict=args.verdict, drill=args.drill)
    print(f"alert={str(result.alert).lower()}", file=out)
    print(f"drill={str(result.drill).lower()}", file=out)
    if result.problem is not None:
        print(f"::error title=Drift drill failed::{result.problem}", file=err)
        return _EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
