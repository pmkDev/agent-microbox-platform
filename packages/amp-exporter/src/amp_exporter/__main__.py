"""``amp-exporter --runs-dir <dir>``: serve metrics of the stored runs in a directory."""

import argparse
import time
from pathlib import Path

from amp_exporter.drift import DEFAULT_BASELINE_RUNS
from amp_exporter.server import start
from amp_exporter.store import FilesystemRunStore, RunStore, SandboxServiceRunStore

_LAYOUTS = {"flat": FilesystemRunStore, "sandbox-service": SandboxServiceRunStore}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="amp-exporter", description=__doc__)
    parser.add_argument("--runs-dir", type=Path, required=True, help="the stored runs")
    parser.add_argument(
        "--layout",
        choices=sorted(_LAYOUTS),
        default="flat",
        help="flat: <run_id>.jsonl beside each other; sandbox-service: runs/<run_id>/",
    )
    parser.add_argument(
        "--baseline-runs",
        type=int,
        default=DEFAULT_BASELINE_RUNS,
        help="runs before the newest in each scenario's drift baseline",
    )
    parser.add_argument("--listen", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=9464, help="port for /metrics")
    parser.add_argument(
        "--refresh-seconds", type=float, default=30.0, help="how often to re-read the store"
    )
    args = parser.parse_args(argv)
    if args.baseline_runs < 1:
        parser.error("--baseline-runs must be at least 1")
    store: RunStore = _LAYOUTS[args.layout](args.runs_dir)
    exporter = start(store, host=args.listen, port=args.port, baseline_runs=args.baseline_runs)
    while True:
        time.sleep(args.refresh_seconds)
        exporter.refresh()


if __name__ == "__main__":
    main()
