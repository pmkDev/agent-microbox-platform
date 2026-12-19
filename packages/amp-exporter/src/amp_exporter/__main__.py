"""``amp-exporter --runs-dir <dir>``: serve metrics of the stored runs in a directory."""

import argparse
import time
from pathlib import Path

from amp_exporter.server import start


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="amp-exporter", description=__doc__)
    parser.add_argument("--runs-dir", type=Path, required=True, help="the stored runs")
    parser.add_argument("--listen", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=9464, help="port for /metrics")
    parser.add_argument(
        "--refresh-seconds", type=float, default=30.0, help="how often to re-read the store"
    )
    args = parser.parse_args(argv)
    exporter = start(args.runs_dir, host=args.listen, port=args.port)
    while True:
        time.sleep(args.refresh_seconds)
        exporter.refresh()


if __name__ == "__main__":
    main()
