"""What the container backend sends to the Worker and reads from its outputs (T1).

Locally the Worker's model handler sends every model call through the PII service and
counts what it detected, from the answer's ``x-amp-pii-detections`` (ADR-0014). The counts
come back with the outputs and become ``RunOutputs.pii``, as the microVM backend's do,
so lite runs have a PII detection rate too. A stub plays the Worker's HTTP API here; the
real one is proven in T2.
"""

import base64
import json
import random
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    PiiCounts,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxId,
)
from amp_sandbox.container import ContainerBackend
from amp_sandbox.testing.contract import commit_all, git
from amp_sandbox.workspace import bundle_start_commit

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
    started: ClassVar[dict[str, Any]] = {}
    start_answer: ClassVar[tuple[int, dict[str, Any]]] = (201, {"sandbox": "ctr-1"})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        type(self).started = json.loads(body)
        status, answer = self.start_answer
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(answer).encode())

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


def packed(tmp_path: Path, content: bytes) -> tuple[Path, str]:
    """A bundle whose one commit has a file with ``content``, and the commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet")
    (repo / "content").write_bytes(content)
    commit = commit_all(repo, "content")
    bundle_start_commit(repo / ".git" / "objects", commit, tmp_path / "workspace.bundle")
    return tmp_path / "workspace.bundle", commit


# Among three sizes in a row, a bundle of every remainder by three; and more than one piece.
@pytest.mark.parametrize("size", [1, 2, 3, 3 * 256 * 1024 + 1])
def test_a_bundle_reaches_the_worker_whole(worker: str, tmp_path: Path, size: int) -> None:
    bundle, commit = packed(tmp_path, random.Random(size).randbytes(size))  # noqa: S311 - test data
    content = bundle.read_bytes()
    backend = ContainerBackend(
        worker_url=worker,
        api_token="dummy-worker-token-0000",  # noqa: S106 - a dummy
        wall_clock_limit_s=10,
    )

    backend.start(
        RunRequest(
            run_id="run-1",
            agent=AgentDefinition(
                "claude-code", "microbox-claude", (), "key-proxy", "claude-haiku-5-5"
            ),
            workspace_repository=None,
            workspace_bundle=bundle,
            base_commit=commit,
            task='say "hi"',
        )
    )

    assert base64.b64decode(_Outputs.started.pop("workspace_bundle")) == content
    assert _Outputs.started == {
        "run_id": "run-1",
        "base_commit": commit,
        "task": 'say "hi"',
        "config": {"toolchains": [], "limits": []},
        "check": None,
        "problem": None,
        "agent": {
            "name": "claude-code",
            "image": "microbox-claude",
            "profiles": [],
            "model": "claude-haiku-5-5",
        },
    }


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        ("repository_config", RunStatus.POLICY_REJECTED),
        ("toolchain", RunStatus.TOOLCHAIN_REJECTED),
        ("start_failed", None),
    ],
)
def test_what_the_repository_asks_for_is_refused_and_not_a_failure(
    worker: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    refused: RunStatus | None,
) -> None:
    said = {"error": error, "message": "not this one"}
    monkeypatch.setattr(_Outputs, "start_answer", (422, said))
    bundle, commit = packed(tmp_path, b"content")
    backend = ContainerBackend(
        worker_url=worker,
        api_token="dummy-worker-token-0000",  # noqa: S106 - a dummy
        wall_clock_limit_s=10,
    )

    with pytest.raises(BackendError, match="not this one") as raised:
        backend.start(
            RunRequest(
                run_id="run-1",
                agent=AgentDefinition("scripted", "scripted", (), "key-proxy"),
                workspace_repository=None,
                workspace_bundle=bundle,
                base_commit=commit,
                task="true",
            )
        )

    status = raised.value.status if isinstance(raised.value, RunRefusedError) else None
    assert status is refused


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
