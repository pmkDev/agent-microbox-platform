"""The container backend reads a run's PII counts from the Worker's outputs (T1).

Locally the Worker's model handler sends every model call through the PII service and
counts what it detected, from the answer's ``x-amp-pii-detections`` (ADR-0014). The counts
come back with the outputs and become ``RunOutputs.pii``, as the microVM backend's do,
so lite runs have a PII detection rate too. A stub plays the Worker's HTTP API here; the
real one is proven in T2.
"""

import json
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import pytest
from amp_sandbox.backend import BackendError, PiiCounts, SandboxId
from amp_sandbox.container import ContainerBackend

SUMMARY = {
    "schema_version": 1,
    "run_id": "run-1",
    "status": "succeeded",
    "exit_code": 0,
    "error": None,
    "duration_ms": 5,
    "denials": {"dns": 0, "tcp": 0, "secret_violation": 0},
}


class _Outputs(BaseHTTPRequestHandler):
    answer: ClassVar[dict[str, Any]] = {}

    def do_GET(self) -> None:
        body = json.dumps(self.answer).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def worker() -> Generator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Outputs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def collect(worker: str, **extra: Any) -> Any:
    _Outputs.answer = {"patch": "", "events": "", "summary": SUMMARY, **extra}
    backend = ContainerBackend(
        worker_url=worker,
        api_token="dummy-worker-token-0000",  # noqa: S106 - a dummy
        wall_clock_limit_s=10,
    )
    return backend.collect(SandboxId("ctr-0123456789abcdef0123456789abcdef"))


def test_the_pii_counts_come_back_with_the_outputs(worker: str) -> None:
    outputs = collect(worker, pii={"model_requests": 2, "detections": 3})
    assert outputs.pii == PiiCounts(model_requests=2, detections=3)


def test_a_run_without_a_scanned_model_request_has_no_counts(worker: str) -> None:
    assert collect(worker).pii is None


@pytest.mark.parametrize(
    "pii",
    [
        {"model_requests": -1, "detections": 0},
        {"model_requests": 0, "detections": 0},
        {"model_requests": 1, "detections": "2"},
        {"model_requests": True, "detections": 0},
        {"model_requests": 1},
        "2",
    ],
)
def test_malformed_counts_are_refused(worker: str, pii: object) -> None:
    with pytest.raises(BackendError, match="pii"):
        collect(worker, pii=pii)
