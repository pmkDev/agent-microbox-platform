"""The exporter service: serves ``/metrics`` and refreshes it from the run store."""

import threading
from dataclasses import dataclass
from pathlib import Path
from wsgiref.simple_server import WSGIServer

from prometheus_client import CollectorRegistry, start_http_server

from amp_exporter.drift import DEFAULT_BASELINE_RUNS
from amp_exporter.metrics import RunHistoryCollector
from amp_exporter.store import FilesystemRunStore, RunStore


@dataclass
class Exporter:
    """A running exporter."""

    collector: RunHistoryCollector
    _server: WSGIServer
    _thread: threading.Thread

    @property
    def port(self) -> int:
        return self._server.server_port

    def refresh(self) -> None:
        self.collector.refresh()

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def start(
    runs: Path | RunStore,
    *,
    host: str,
    port: int,
    baseline_runs: int = DEFAULT_BASELINE_RUNS,
) -> Exporter:
    """Read the store once and serve its metrics on ``host:port`` (0 picks a free port)."""
    store = FilesystemRunStore(runs) if isinstance(runs, Path) else runs
    collector = RunHistoryCollector(store, baseline_runs=baseline_runs)
    collector.refresh()
    # Its own registry: only the exporter's series, no process or platform defaults.
    registry = CollectorRegistry()
    registry.register(collector)
    server, thread = start_http_server(port, addr=host, registry=registry)
    return Exporter(collector, server, thread)
