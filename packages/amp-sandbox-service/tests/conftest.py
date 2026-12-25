"""The sandbox service with the fake backend, for every test of it."""

import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest
import uvicorn
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient
from starlette.types import ASGIApp

AGENTS_TOML = """
[agents.claude-code]
image = "microbox-claude"
profiles = ["amp-host-service"]
secret_source = "key-proxy"
"""


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[str, str]:
    repo = tmp_path / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    return repo.as_uri(), git(repo, "rev-parse", "HEAD")


@pytest.fixture
def agents_file(tmp_path: Path) -> Path:
    path = tmp_path / "agents.toml"
    path.write_text(AGENTS_TOML)
    return path


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)


@pytest.fixture
def store() -> InMemoryObjectStore:
    return InMemoryObjectStore()


@pytest.fixture
def handover(tmp_path: Path) -> Path:
    """The hand-over storage."""
    directory = tmp_path / "handover"
    directory.mkdir()
    return directory


@pytest.fixture
def client(
    agents_file: Path, backend: FakeBackend, store: InMemoryObjectStore, handover: Path
) -> Iterator[TestClient]:
    app = create_app(agents_file=agents_file, backend=backend, store=store, handover=handover)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


Serve = Callable[[ASGIApp], int]


@pytest.fixture
def serve() -> Iterator[Serve]:
    """Serves an application as the service's command does, on a free loopback port, until
    the test has ended; answers the port."""
    with ExitStack() as stop:

        def start(app: ASGIApp) -> int:
            listener = socket.create_server(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
            thread = threading.Thread(target=server.run, args=([listener],))

            def end() -> None:
                server.should_exit = True
                thread.join()

            thread.start()
            stop.callback(end)
            deadline = time.monotonic() + 10
            while not server.started:
                assert time.monotonic() < deadline, "the server did not start"
                time.sleep(0.01)
            return int(listener.getsockname()[1])

        yield start


@pytest.fixture
def body(workspace: tuple[str, str]) -> dict[str, object]:
    """A complete ``POST /v1/runs`` body whose task succeeds at once."""
    repository, base_commit = workspace
    return {
        "agent": "claude-code",
        "workspace_repository": repository,
        "base_commit": base_commit,
        "task": "true",
    }
