"""The sandbox service with the fake backend, for every test of it."""

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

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
def client(
    agents_file: Path, backend: FakeBackend, store: InMemoryObjectStore
) -> Iterator[TestClient]:
    with TestClient(create_app(agents_file=agents_file, backend=backend, store=store)) as client:
        yield client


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
