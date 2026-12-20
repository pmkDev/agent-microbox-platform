"""The SandboxBackend contract suite (seam 2), reusable for every backend.

A backend's test module subclasses :class:`BackendContract` and provides the
``make_backend`` fixture::

    class TestMyBackend(BackendContract):
        @pytest.fixture
        def make_backend(self) -> MakeBackend:
            return lambda config: MyBackend(...)

``make_backend`` gets a :class:`BackendConfig`: ``model_credential`` is what the
backend's credential holder (key proxy, Worker secret) holds; the agent must never
see it. ``wall_clock_limit_s`` bounds each run. The ``workspace`` fixture builds a
local git repository; a backend that cannot reach local paths overrides it.

Every case drives the backend only through :mod:`amp_sandbox.run` and the
interface, and checks what comes out: events, patch, summary and ``live()``.
"""

import contextlib
import json
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from amp_sandbox.backend import (
    DUMMY_MODEL_KEY,
    AgentDefinition,
    BackendError,
    RunOutputs,
    RunRequest,
    RunStatus,
    SandboxBackend,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.run import execute_run, open_sandbox

#: Planted as the credential the backend holds. It must never reach the agent.
PLANTED_CREDENTIAL = "dummy-planted-credential-0000"
FORBIDDEN_HOST = "forbidden.example"
AGENT = AgentDefinition(
    name="contract-agent",
    image="microbox-claude",
    profiles=("offline",),
    secret_source="key-proxy",  # noqa: S106 - names the credential holder, not a credential
)


@dataclass(frozen=True)
class BackendConfig:
    model_credential: str
    wall_clock_limit_s: float


MakeBackend = Callable[[BackendConfig], SandboxBackend]


@dataclass(frozen=True)
class Workspace:
    repository: str
    base_commit: str


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed git arguments in a test-owned repository
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout


def parse_events(events: bytes) -> list[dict[str, object]]:
    return [json.loads(line) for line in events.decode().splitlines()]


class BackendContract:
    """The cases every SandboxBackend must pass."""

    @pytest.fixture
    def make_backend(self) -> MakeBackend:
        raise NotImplementedError("a backend's test class provides make_backend")

    @pytest.fixture
    def backend(self, make_backend: MakeBackend) -> SandboxBackend:
        return make_backend(BackendConfig(PLANTED_CREDENTIAL, wall_clock_limit_s=20.0))

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Workspace:
        repo = tmp_path / "workspace"
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        (repo / "README.md").write_text("hello\n")
        git(repo, "add", "README.md")
        git(
            repo,
            "-c",
            "user.name=contract",
            "-c",
            "user.email=contract@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "base",
        )
        return Workspace(
            repository=repo.as_uri(), base_commit=git(repo, "rev-parse", "HEAD").strip()
        )

    def request(self, workspace: Workspace, task: str, run_id: str = "contract-run") -> RunRequest:
        return RunRequest(
            run_id=run_id,
            agent=AGENT,
            workspace_repository=workspace.repository,
            base_commit=workspace.base_commit,
            task=task,
        )

    def run(self, backend: SandboxBackend, workspace: Workspace, task: str) -> RunOutputs:
        return execute_run(backend, self.request(workspace, task))

    def test_the_event_file_comes_back(self, backend: SandboxBackend, workspace: Workspace) -> None:
        outputs = self.run(backend, workspace, "true")

        events = parse_events(outputs.events)
        assert events, "the event file is empty"
        assert all(event["schema_version"] == 1 for event in events)
        assert all(event["run_id"] == "contract-run" for event in events)
        assert events[0]["type"] == "run_started"
        assert events[-1]["type"] == "run_finished"
        assert events[-1]["status"] == "succeeded"
        assert events[-1]["exit_code"] == 0
        assert outputs.summary.status is RunStatus.SUCCEEDED

    def test_the_output_is_a_patch_against_the_base_commit(
        self, backend: SandboxBackend, workspace: Workspace, tmp_path: Path
    ) -> None:
        outputs = self.run(
            backend, workspace, "echo changed > README.md && printf 'new\\n' > added.txt"
        )

        assert outputs.patch, "a run that changed files returned no patch"
        checkout = tmp_path / "apply"
        git(tmp_path, "clone", "--quiet", workspace.repository, str(checkout))
        git(checkout, "checkout", "--quiet", "--detach", workspace.base_commit)
        patch_file = tmp_path / "run.patch"
        patch_file.write_bytes(outputs.patch)
        git(checkout, "apply", "--index", str(patch_file))
        assert (checkout / "README.md").read_text() == "changed\n"
        assert (checkout / "added.txt").read_text() == "new\n"

    def test_a_forbidden_host_is_blocked_and_reported_as_a_denial_event(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        outputs = self.run(
            backend,
            workspace,
            f"curl -sS --max-time 10 https://{FORBIDDEN_HOST}/ > curl.out 2>&1;"
            ' echo "curl-exit=$?" > curl.exit; exit 0',
        )

        denials = [e for e in parse_events(outputs.events) if e["type"] == "denial"]
        assert any(d["destination"] == FORBIDDEN_HOST for d in denials), denials
        assert all(d["kind"] in ("dns", "tcp") for d in denials)
        counts = outputs.summary.denials
        assert counts.dns + counts.tcp == len(denials)
        assert b"curl-exit=" in outputs.patch
        assert b"curl-exit=0" not in outputs.patch, "the request to the forbidden host succeeded"

    def test_the_agent_sees_only_a_dummy_key(
        self, backend: SandboxBackend, workspace: Workspace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The credential is also in the environment of the process that drives the backend.
        monkeypatch.setenv("ANTHROPIC_API_KEY", PLANTED_CREDENTIAL)

        outputs = self.run(backend, workspace, "env > agent-env.txt")

        environment = outputs.patch.decode()
        assert f"+ANTHROPIC_API_KEY={DUMMY_MODEL_KEY}" in environment.splitlines()
        everything = outputs.patch + outputs.events + json.dumps(outputs.summary.to_json()).encode()
        assert PLANTED_CREDENTIAL.encode() not in everything

    @pytest.mark.parametrize(
        ("task", "status"),
        [
            pytest.param("true", RunStatus.SUCCEEDED, id="succeeded"),
            pytest.param(
                "echo partial > partial.txt; exit 3", RunStatus.AGENT_FAILED, id="failure"
            ),
        ],
    )
    def test_the_sandbox_is_destroyed_after_the_run_ends(
        self, backend: SandboxBackend, workspace: Workspace, task: str, status: RunStatus
    ) -> None:
        outputs = self.run(backend, workspace, task)

        assert outputs.summary.status is status
        assert backend.live() == frozenset()

    def test_a_failed_agent_keeps_no_patch_and_reports_its_exit_code(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        outputs = self.run(backend, workspace, "echo partial > partial.txt; exit 3")

        assert outputs.patch == b""
        assert outputs.summary.exit_code == 7
        assert outputs.summary.error is not None
        assert "3" in outputs.summary.error

    def test_the_sandbox_is_destroyed_after_a_limit(
        self, make_backend: MakeBackend, workspace: Workspace
    ) -> None:
        backend = make_backend(BackendConfig(PLANTED_CREDENTIAL, wall_clock_limit_s=1.0))

        outputs = self.run(backend, workspace, "echo partial > partial.txt; sleep 60")

        assert outputs.summary.status is RunStatus.LIMIT_REACHED
        assert outputs.summary.duration_ms < 30_000
        assert outputs.patch == b""
        limits = [e for e in parse_events(outputs.events) if e["type"] == "limit_reached"]
        assert [e["limit"] for e in limits] == ["wall_clock"]
        assert backend.live() == frozenset()

    def test_the_sandbox_is_destroyed_after_an_exception(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        class CallerFailedError(Exception):
            pass

        seen: list[frozenset[SandboxId]] = []

        def fail_inside_the_sandbox() -> None:
            with open_sandbox(backend, self.request(workspace, "true")) as sandbox:
                seen.append(backend.live())
                seen.append(frozenset({sandbox}))
                raise CallerFailedError

        with pytest.raises(CallerFailedError):
            fail_inside_the_sandbox()

        assert seen[0] == seen[1], "the sandbox was not live inside the block"
        assert backend.live() == frozenset()

    def test_a_start_that_fails_leaves_no_sandbox(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        missing = Workspace(workspace.repository, base_commit="0" * 40)

        with pytest.raises(BackendError):
            self.run(backend, missing, "true")

        assert backend.live() == frozenset()

    def test_destroy_during_exec_ends_the_task(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        sandbox = backend.start(self.request(workspace, "sleep 60"))
        destroyer = threading.Timer(1.0, backend.destroy, args=(sandbox,))
        destroyer.start()
        started = time.monotonic()

        with contextlib.suppress(SandboxGoneError):
            backend.exec(sandbox)

        destroyer.join()
        assert time.monotonic() - started < 30
        assert backend.live() == frozenset()
        with pytest.raises(SandboxGoneError):
            backend.collect(sandbox)
