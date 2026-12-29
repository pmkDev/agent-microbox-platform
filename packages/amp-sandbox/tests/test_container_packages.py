"""How a run's locked packages get into a lite-mode box, and how the pods that fetch them are
configured (T1).

A stub plays the Worker's HTTP API; that the packages install in the real container is proven in
T2 (``TestPackages`` of ``t2_container_backend.py``).
"""

import base64
import dataclasses
import hashlib
import io
import json
import tarfile
import threading
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    PackagesId,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxGoneError,
)
from amp_sandbox.container import ContainerBackend
from amp_sandbox.handover import PACKAGE_CACHE_NAME, HandoverDirectory
from amp_sandbox.lockfiles import locked_packages
from amp_sandbox.package_pods import PackagePodConfig, PackagePodConfigError, RunPackages
from amp_sandbox.testing.contract import commit_all, git
from amp_sandbox.workspace import bundle_start_commit

# A name that needs more than one tar header, a content that is no multiple of a tar block, and
# more than one piece of what is sent at once.
VERSION = "1.0." + "1" * 90
WHEEL = f"some_package-{VERSION}-py3-none-any.whl"
CONTENT = b"not a real wheel" * 50_000 + b"!"
SHA256 = hashlib.sha256(CONTENT).hexdigest()
LOCK = f"""
version = 1
requires-python = ">=3.13"

[[package]]
name = "own"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{{ name = "some-package" }}]

[[package]]
name = "some-package"
version = "{VERSION}"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "https://files.pythonhosted.org/{WHEEL}", hash = "sha256:{SHA256}" }}]
"""
CONFIG = """
lockfiles = ["uv.lock"]

[toolchains]
python = "3.13.18"
"""


@dataclass
class Worker:
    url: str = ""
    put_status: int = 204
    on_start: Callable[[], None] = lambda: None
    archive: bytes = b""
    requests: list[str] = field(default_factory=list[str])
    outputs: Mapping[str, object] = field(default_factory=dict[str, object])


@pytest.fixture
def worker() -> Generator[Worker]:
    state = Worker()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, answer: object = None) -> None:
            state.requests.append(f"{self.command} {self.path}")
            body = b"" if answer is None else json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            state.on_start()
            self._answer(201, {"sandbox": "ctr-1"})

        def do_PUT(self) -> None:
            state.archive = self.rfile.read(int(self.headers["content-length"]))
            self._answer(state.put_status, None if state.put_status == 204 else {"error": "no"})

        def do_GET(self) -> None:
            self._answer(200, state.outputs)

        def do_DELETE(self) -> None:
            self._answer(204)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def request_with_a_lockfile(tmp_path: Path) -> RunRequest:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet")
    (repo / ".amp.toml").write_text(CONFIG)
    (repo / "uv.lock").write_text(LOCK)
    commit = commit_all(repo, "content")
    bundle = tmp_path / "workspace.bundle"
    bundle_start_commit(repo / ".git" / "objects", commit, bundle)
    return RunRequest(
        run_id="run-1",
        agent=AgentDefinition("scripted", "microbox-claude", (), "key-proxy", "claude-haiku-5-5"),
        workspace_repository=None,
        workspace_bundle=bundle,
        base_commit=commit,
        task="true",
    )


@pytest.fixture
def handover(tmp_path: Path) -> Path:
    directory = tmp_path / "handover"
    directory.mkdir()
    return directory


def backend_of(worker: Worker, handover: Path) -> ContainerBackend:
    storage = HandoverDirectory(handover)

    def fetch(packages: PackagesId, stopped: threading.Event) -> Mapping[str, object]:
        [locked] = locked_packages({"uv.lock": LOCK.encode()}, {"python": "3.13.18"})
        (storage.fetched(packages) / locked.stored_name).write_bytes(CONTENT)
        return {"error": None}

    return ContainerBackend(
        worker_url=worker.url,
        api_token="dummy-worker-token-0000",  # noqa: S106 - a dummy
        wall_clock_limit_s=10,
        scratch=handover,
        packages=RunPackages(
            fetch=fetch, handover=storage, max_bundle_bytes=ContainerBackend.max_bundle_bytes
        ),
    )


def with_packages(backend: ContainerBackend, request: RunRequest) -> RunRequest:
    return dataclasses.replace(request, packages=backend.fetch_packages(request))


def test_the_fetched_packages_reach_the_worker_as_an_archive_that_tar_reads(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    backend = backend_of(worker, handover)
    request = with_packages(backend, request_with_a_lockfile)

    backend.start(request)

    assert worker.requests == ["POST /v1/sandboxes", "PUT /v1/sandboxes/ctr-1/packages"]
    with tarfile.open(fileobj=io.BytesIO(worker.archive)) as archive:
        files = {entry.name: entry for entry in archive if entry.isfile()}
        [wheel] = [name for name in files if name.endswith(WHEEL)]
        content = archive.extractfile(files[wheel])
        assert content is not None
        assert content.read() == CONTENT
        # What installs them in the box can be run there.
        assert {entry.mode for name, entry in files.items() if name.endswith("install.sh")} == {
            0o755
        }
    # Only what was fetched waits for the check box; the copy that was sent is gone.
    assert {entry.name for entry in handover.iterdir()} == {request.packages, PACKAGE_CACHE_NAME}


def test_the_packages_of_a_run_that_has_ended_are_kept_for_later_ones(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    backend = backend_of(worker, handover)
    packages = backend.fetch_packages(request_with_a_lockfile)
    assert packages is not None

    backend.remove_packages(packages)

    assert [entry.name for entry in handover.iterdir()] == [PACKAGE_CACHE_NAME]
    [entry] = (handover / PACKAGE_CACHE_NAME).iterdir()
    assert entry.name == f"sha256-{SHA256}"
    assert entry.read_bytes() == CONTENT


def test_a_box_that_does_not_take_the_packages_is_destroyed(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    worker.put_status = 500
    backend = backend_of(worker, handover)
    request = with_packages(backend, request_with_a_lockfile)

    with pytest.raises(BackendError, match="did not take the packages"):
        backend.start(request)

    assert worker.requests[-1] == "DELETE /v1/sandboxes/ctr-1"


def test_a_run_stopped_while_its_packages_are_sent_ends_there_and_its_box_is_destroyed(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    backend = backend_of(worker, handover)
    request = with_packages(backend, request_with_a_lockfile)
    worker.on_start = request.stopped.set

    with pytest.raises(SandboxGoneError, match="stopped while the packages were sent"):
        backend.start(request)

    # The stub can note the request that was broken off after this one.
    assert "DELETE /v1/sandboxes/ctr-1" in worker.requests


def test_no_box_starts_without_the_packages_that_the_repository_asks_for(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    with pytest.raises(BackendError):
        backend_of(worker, handover).start(request_with_a_lockfile)

    assert worker.requests == []


def test_a_fetch_that_was_refused_ends_the_run_and_leaves_nothing(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    packages = RunPackages(
        fetch=lambda _packages, _stopped: {"error": "some-package has another hash"},
        handover=HandoverDirectory(handover),
        max_bundle_bytes=ContainerBackend.max_bundle_bytes,
    )

    with pytest.raises(RunRefusedError, match="another hash") as refused:
        packages.fetch_packages(request_with_a_lockfile)

    assert refused.value.status is RunStatus.PACKAGES_REJECTED
    assert [entry.name for entry in handover.iterdir()] == [PACKAGE_CACHE_NAME]
    assert list((handover / PACKAGE_CACHE_NAME).iterdir()) == []


def test_a_package_that_was_missing_ends_the_run_as_packages_rejected_everywhere(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest
) -> None:
    summary = {
        "schema_version": 1,
        "run_id": "run-1",
        "status": "agent_failed",
        "exit_code": int(RunStatus.AGENT_FAILED),
        "error": "the agent exited with code 1",
        "duration_ms": 5,
        "denials": {"dns": 0, "tcp": 0, "secret_violation": 0},
    }
    worker.outputs = {
        "summary": summary,
        "patch": base64.b64encode(b"half a change").decode(),
        "events": "\n".join(
            json.dumps(event)
            for event in [{"type": "run_started"}, {"type": "run_finished", **summary}]
        ),
        "problem": base64.b64encode(b"missing\nleft-pad\n1.3.0\nnpm could not\n").decode(),
    }
    backend = backend_of(worker, handover)
    sandbox = backend.start(with_packages(backend, request_with_a_lockfile))

    outputs = backend.collect(sandbox)

    assert outputs.summary.status is RunStatus.PACKAGES_REJECTED
    assert "left-pad" in str(outputs.summary.error)
    assert outputs.patch == b""
    [_, finished] = [json.loads(line) for line in outputs.events.splitlines()]
    assert finished["status"] == outputs.summary.status.label
    assert finished["exit_code"] == int(RunStatus.PACKAGES_REJECTED)
    assert finished["error"] == outputs.summary.error


@pytest.mark.parametrize("problem", ["not base64!", "bWlzc2luZw"])
def test_a_malformed_problem_is_an_error_of_the_worker(
    worker: Worker, handover: Path, request_with_a_lockfile: RunRequest, problem: str
) -> None:
    summary = {
        "schema_version": 1,
        "run_id": "run-1",
        "status": "succeeded",
        "exit_code": 0,
        "error": None,
        "duration_ms": 5,
        "denials": {"dns": 0, "tcp": 0, "secret_violation": 0},
    }
    worker.outputs = {"summary": summary, "patch": "", "events": "", "problem": problem}
    backend = backend_of(worker, handover)
    sandbox = backend.start(with_packages(backend, request_with_a_lockfile))

    with pytest.raises(BackendError, match="not base64"):
        backend.collect(sandbox)


POD_CONFIG = """
namespace = "amp-runs"
image = "amp-sandbox-service:dev"
uid = 10001
policy_canary = "10.0.0.4:6443"
"""


def test_the_pods_configuration_is_read_with_its_defaults() -> None:
    config = PackagePodConfig.from_toml(POD_CONFIG + "apparmor = false\n")

    assert (config.namespace, config.uid, config.apparmor) == ("amp-runs", 10001, False)
    assert PackagePodConfig.from_toml(POD_CONFIG).apparmor


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("namespace = ", "not TOML"),
        (POD_CONFIG + 'token = "x"', "unknown keys: \\['token'\\]"),
        (POD_CONFIG.replace("uid = 10001", ""), "missing keys: \\['uid'\\]"),
        (POD_CONFIG.replace("10001", "true"), "uid must be a whole number"),
        (POD_CONFIG.replace("10001", "0"), "do not run as root"),
        (POD_CONFIG.replace("10.0.0.4:6443", ""), "policy_canary must be text"),
        (POD_CONFIG + 'apparmor = "no"', "apparmor must be true or false"),
    ],
)
def test_a_configuration_that_cannot_be_used_says_why(text: str, why: str) -> None:
    with pytest.raises(PackagePodConfigError, match=why):
        PackagePodConfig.from_toml(text)
