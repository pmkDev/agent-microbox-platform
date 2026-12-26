"""The SandboxBackend contract suite (seam 2), reusable for every backend.

A backend's test module subclasses :class:`BackendContract` and provides the
``make_backend`` fixture::

    class TestMyBackend(BackendContract):
        @pytest.fixture
        def make_backend(self) -> MakeBackend:
            return lambda config: MyBackend(...)

``make_backend`` gets a :class:`BackendConfig`: ``model_credential`` is what the
backend's credential holder (key proxy, Worker secret) holds; the agent must never
see it. ``wall_clock_limit_s`` bounds each run that names no limit of its own. The
``workspace`` fixture builds a local git repository; a backend that cannot reach local paths
overrides it. ``agent`` is the agent definition the cases run, ``box_root`` the top of what
an agent finds in its box, ``run_limit_s`` a time limit that is enough for a short task, and
``begun_after_s`` how long after its start a task runs for certain.

``RepositoryConfigContract`` adds the cases for a backend that gives a box what the repository
config names; it needs ``python@3.13.18`` on offer, the version the message's example names.
Among them are those of the check box, which such a backend runs a config's checks in.

Every case drives the backend only through :mod:`amp_sandbox.run` and the
interface, and checks what comes out: events, patch, summary and ``live()``.
"""

import contextlib
import dataclasses
import hashlib
import json
import random
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest

from amp_sandbox.backend import (
    DUMMY_MODEL_KEY,
    AgentDefinition,
    BackendError,
    Check,
    CheckResult,
    CheckStatus,
    RunOutputs,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxBackend,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.checks import run_checks
from amp_sandbox.repository_config import CONFIG_NAME, EXAMPLE
from amp_sandbox.run import execute_run, open_sandbox
from amp_sandbox.workspace import bundle_start_commit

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

#: Searches every file the agent can read below ROOT, and every object of every git
#: repository there, for a secret of an old commit and for a marker of the start commit. The
#: two are put together here, so that the task itself does not hold them.
SEARCH = r"""
look() {
  find ROOT -xdev -type f -exec grep -l -a -e "$1" {} + 2>/dev/null
  find ROOT -xdev -type d -name objects 2>/dev/null | while read -r found; do
    git --git-dir="${found%/objects}" cat-file --batch-all-objects --batch 2>/dev/null |
      grep -a -q -e "$1" && echo "$found"
  done
}
old=$(look "dummy-old-""secret-0000")
new=$(look "dummy-new-""marker-0000")
printf 'old: %s\n' "$old" >found.txt
printf 'new: %s\n' "$new" >>found.txt
"""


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


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "--all")
    identity = ("-c", "user.name=contract", "-c", "user.email=contract@example.invalid")
    git(repo, *identity, "commit", "--quiet", "--message", message)
    return git(repo, "rev-parse", "HEAD").strip()


def commit_large_similar_files(repo: Path) -> str:
    """Commit two files of 80 MiB that differ in one line: git packs one as its difference from
    the other, in less than 1 MiB, and needs both in memory to take that in. Returns the commit."""
    for name in ("one", "two"):
        with (repo / f"large-{name}.bin").open("wb") as file:
            file.truncate(80 * 1024 * 1024)
            file.write(f"{name}\n".encode())
    return commit_all(repo, "large, similar files")


def make_repeating_repository(repo: Path) -> str:
    """A repository of a few KiB whose one commit unpacks to 2 GB: a file of zeros, under
    200 names. Returns the commit."""
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "zeros").write_bytes(bytes(10_000_000))
    blob = git(repo, "hash-object", "-w", "zeros").strip()
    (repo / "zeros").unlink()
    entries = [("--cacheinfo", f"100644,{blob},zeros-{number}") for number in range(200)]
    git(repo, "update-index", "--add", *(part for entry in entries for part in entry))
    identity = ("-c", "user.name=contract", "-c", "user.email=contract@example.invalid")
    git(repo, *identity, "commit", "--quiet", "--message", "zeros")
    return git(repo, "rev-parse", "HEAD").strip()


def make_endless_repository(repo: Path) -> str:
    """A repository of a few hundred bytes whose one commit holds 10^12 directories and no
    file. Returns the commit."""
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    level = repo / "level"
    level.write_text("")
    tree = git(repo, "hash-object", "-w", "-t", "tree", "level").strip()
    for _ in range(12):
        level.write_bytes(b"".join(b"40000 d%d\0" % i + bytes.fromhex(tree) for i in range(10)))
        tree = git(repo, "hash-object", "-w", "-t", "tree", "level").strip()
    identity = ("-c", "user.name=contract", "-c", "user.email=contract@example.invalid")
    return git(repo, *identity, "commit-tree", tree, "-m", "endless").strip()


def configured_repository(repo: Path, config: str) -> str:
    """A repository whose one commit has the repository config ``config``. Returns the commit."""
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    (repo / CONFIG_NAME).write_text(config)
    return commit_all(repo, "configured")


def parse_events(events: bytes) -> list[dict[str, object]]:
    return [json.loads(line) for line in events.decode().splitlines()]


class BackendCases:
    """What the cases of every contract have: a backend and a request to it."""

    agent: ClassVar[AgentDefinition] = AGENT
    box_root: ClassVar[str] = "/"
    run_limit_s: ClassVar[float] = 20.0
    begun_after_s: ClassVar[float] = 2.0

    @pytest.fixture
    def make_backend(self) -> MakeBackend:
        raise NotImplementedError("a backend's test class provides make_backend")

    @pytest.fixture
    def backend(self, make_backend: MakeBackend) -> SandboxBackend:
        return make_backend(BackendConfig(PLANTED_CREDENTIAL, self.run_limit_s))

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
            agent=self.agent,
            workspace_repository=workspace.repository,
            base_commit=workspace.base_commit,
            task=task,
        )


class BackendContract(BackendCases):
    """The cases every SandboxBackend must pass."""

    def hand_over(self, backend: SandboxBackend, repo: Path, commit: str, task: str) -> RunOutputs:
        """Run ``task`` on ``commit`` of ``repo`` as a repository the caller hands over."""
        bundle = repo.with_suffix(".bundle")
        bundle_start_commit(repo / ".git" / "objects", commit, bundle)
        request = RunRequest(
            run_id="contract-run",
            agent=self.agent,
            workspace_repository=None,
            workspace_bundle=bundle,
            base_commit=commit,
            task=task,
        )
        return execute_run(backend, request)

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

    def test_a_secret_of_an_old_commit_is_nowhere_in_the_box(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        repo = tmp_path / "handed-over"
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        (repo / "config.env").write_text("TOKEN=dummy-old-secret-0000\n")
        commit_all(repo, "oops")
        git(repo, "tag", "old")
        (repo / "config.env").write_text("TOKEN=dummy-new-marker-0000\n")
        commit = commit_all(repo, "clean")

        outputs = self.hand_over(backend, repo, commit, SEARCH.replace("ROOT", self.box_root))

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        found = [line for line in outputs.patch.decode().splitlines() if line.startswith("+")]
        assert "+old: " in found, found
        # The search finds what is there.
        assert any(line.endswith("/config.env") for line in found), found

    def test_a_handed_over_repository_of_many_megabytes_arrives_whole(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        repo = tmp_path / "handed-over"
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        # Random, so it does not compress; seeded, so a failure can be repeated.
        content = random.Random(52).randbytes(20 * 1024 * 1024)  # noqa: S311 - test data
        (repo / "large.bin").write_bytes(content)
        commit = commit_all(repo, "large")

        outputs = self.hand_over(backend, repo, commit, "sha256sum large.bin > sum.txt")

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        assert hashlib.sha256(content).hexdigest() in outputs.patch.decode()

    def test_a_workspace_that_unpacks_beyond_the_limit_never_runs(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        commit = make_repeating_repository(tmp_path / "handed-over")

        # A backend refuses it at start, or the run ends without its agent.
        with contextlib.suppress(BackendError):
            outputs = self.hand_over(backend, tmp_path / "handed-over", commit, "true")
            assert outputs.summary.status is RunStatus.INTERNAL_ERROR
            assert "unpacks to more than" in (outputs.summary.error or "")

        assert backend.live() == frozenset()

    def test_a_small_bundle_of_countless_directories_is_refused(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        commit = make_endless_repository(tmp_path / "handed-over")

        try:
            outputs = self.hand_over(backend, tmp_path / "handed-over", commit, "true")
            assert outputs.summary.status is RunStatus.INTERNAL_ERROR
            refusal = outputs.summary.error or ""
        except BackendError as error:
            refusal = str(error)

        # By the count, not by a time limit.
        assert "200000 files and directories" in refusal
        assert backend.live() == frozenset()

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

    @pytest.mark.parametrize(
        ("backends", "requests", "status"),
        [
            pytest.param("run_limit_s", 1.0, RunStatus.LIMIT_REACHED, id="less-time"),
            pytest.param(1.0, "run_limit_s", RunStatus.SUCCEEDED, id="more-time"),
        ],
    )
    def test_a_request_has_its_own_time_limit(
        self,
        make_backend: MakeBackend,
        workspace: Workspace,
        backends: float | str,
        requests: float | str,
        status: RunStatus,
    ) -> None:
        def seconds(limit: float | str) -> float:
            return self.run_limit_s if isinstance(limit, str) else limit

        backend = make_backend(BackendConfig(PLANTED_CREDENTIAL, seconds(backends)))
        request = self.request(workspace, "sleep 3; echo done > done.txt")

        outputs = execute_run(backend, dataclasses.replace(request, time_limit_s=seconds(requests)))

        assert outputs.summary.status is status, outputs.summary
        assert (b"+done" in outputs.patch) == (status is RunStatus.SUCCEEDED)
        reached = [e for e in parse_events(outputs.events) if e["type"] == "limit_reached"]
        assert [e["limit_ms"] for e in reached] == ([1000] if status.value else [])

    def test_a_stopped_run_ends_with_its_events_and_the_others_go_on(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        stopped = self.request(workspace, "echo partial > partial.txt; sleep 600", "stopped-run")
        lasts = int(self.begun_after_s) + 5
        other = self.request(workspace, f"sleep {lasts}; echo done > done.txt", "other-run")
        with ThreadPoolExecutor() as threads:
            runs = [threads.submit(execute_run, backend, request) for request in (stopped, other)]
            time.sleep(self.begun_after_s)
            assert len(backend.live()) == 2
            stopped.stopped.set()
            began = time.monotonic()
            outputs = runs[0].result(timeout=60)
            assert time.monotonic() - began < 30
            assert len(backend.live()) == 1, "stopping one run ended the other"
            others = runs[1].result(timeout=self.run_limit_s)

        assert outputs.summary.status is RunStatus.INTERNAL_ERROR
        assert "stopped" in (outputs.summary.error or "")
        assert "microbox stop" not in (outputs.summary.error or ""), "the box was not destroyed"
        assert outputs.patch == b""
        events = parse_events(outputs.events)
        assert events[0]["type"] == "run_started"
        assert (events[-1]["type"], events[-1]["status"]) == ("run_finished", "internal_error")
        assert {event["run_id"] for event in events} == {"stopped-run"}
        assert others.summary.status is RunStatus.SUCCEEDED, others.summary
        assert b"+done" in others.patch
        assert backend.live() == frozenset()

    def test_a_run_that_is_stopped_before_its_task_never_runs_it(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        request = self.request(workspace, "true")
        request.stopped.set()

        with pytest.raises(SandboxGoneError):
            execute_run(backend, request)

        assert backend.live() == frozenset()


class RepositoryConfigContract(BackendContract):
    """The cases of a backend that reads the repository config (``.amp.toml``)."""

    def outcome(
        self, backend: SandboxBackend, repo: Path, config: str, task: str
    ) -> tuple[RunStatus, str, RunOutputs | None]:
        """How a run on a repository with ``config`` ends, whether the backend refuses it at
        start or the run ends without its agent."""
        commit = configured_repository(repo, config)
        try:
            outputs = self.hand_over(backend, repo, commit, task)
        except RunRefusedError as refused:
            return refused.status, str(refused), None
        return outputs.summary.status, outputs.summary.error or "", outputs

    def policy(self, outputs: RunOutputs | None) -> dict[str, Any]:
        assert outputs is not None
        return cast(dict[str, Any], parse_events(outputs.events)[0]["policy"])

    def test_the_agent_works_with_exactly_the_version_the_config_names(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        # EXAMPLE is what the message to a repository without the file shows.
        task = "python3 --version > version.txt; command -v python3 >> version.txt"

        status, error, outputs = self.outcome(backend, tmp_path / "repo", EXAMPLE, task)

        assert status is RunStatus.SUCCEEDED, error
        assert outputs is not None
        assert "+Python 3.13.18" in outputs.patch.decode().splitlines()
        [toolchain] = self.policy(outputs)["toolchains"]
        assert (toolchain["name"], toolchain["version"]) == ("python", "3.13.18")

    def test_a_version_that_is_not_offered_ends_the_run_and_lists_what_is(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        config = '[toolchains]\npython = "3.13.1"\n'

        status, error, outputs = self.outcome(backend, tmp_path / "repo", config, "echo > ran")

        assert status is RunStatus.TOOLCHAIN_REJECTED, error
        assert "python@3.13.1`" in error
        assert "available: " in error
        assert "python@3.13.18" in error.split("available: ", 1)[1]
        assert outputs is None or outputs.patch == b""
        assert backend.live() == frozenset()

    @pytest.mark.parametrize(
        ("written", "said"),
        [
            pytest.param('image = "mine"\n', "unknown key `image`", id="unknown"),
            pytest.param("[packages]\nonline_scripts = []\n", "is reserved", id="reserved"),
            pytest.param("[limits]\nmemory_mib = 5120\n", "needs a reason", id="no-reason"),
            pytest.param("[toolchains\n", "not TOML", id="malformed"),
        ],
    )
    def test_a_config_that_is_refused_ends_the_run_before_its_agent(
        self, backend: SandboxBackend, tmp_path: Path, written: str, said: str
    ) -> None:
        status, error, outputs = self.outcome(backend, tmp_path / "repo", written, "echo > ran")

        assert status is RunStatus.POLICY_REJECTED, error
        assert said in error
        assert outputs is None or outputs.patch == b""
        assert backend.live() == frozenset()

    def test_a_limit_with_a_reason_is_in_force_and_on_record(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        config = '[limits]\nmemory_mib = { value = 5120, reason = "the \\"linker\\" needs it" }\n'

        status, error, outputs = self.outcome(backend, tmp_path / "repo", config, "echo > ran")

        assert status is RunStatus.SUCCEEDED, error
        [limit] = self.policy(outputs)["limits"]
        assert (limit["limit"], limit["value"]) == ("memory_mib", 5120)
        assert limit["reason"] == 'the "linker" needs it'

    def test_an_agent_that_changes_the_config_changes_nothing_about_its_own_run(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        config = EXAMPLE + '[limits]\nmemory_mib = { value = 5120, reason = "r" }\n'
        # Another version, no limit, a key that is refused: whatever reads it now would show it.
        task = (
            "python3 --version > version.txt; "
            f'printf \'image = "mine"\\n[toolchains]\\npython = "3.12.0"\\n\' > {CONFIG_NAME}; '
            "python3 --version >> version.txt"
        )

        status, error, outputs = self.outcome(backend, tmp_path / "repo", config, task)

        assert status is RunStatus.SUCCEEDED, error
        assert outputs is not None
        added = [line for line in outputs.patch.decode().splitlines() if line.startswith("+")]
        assert added.count("+Python 3.13.18") == 2
        # The change itself is work like any other: a person decides on it with the patch.
        assert '+image = "mine"' in added
        policy = self.policy(outputs)
        assert [t["version"] for t in policy["toolchains"]] == ["3.13.18"]
        assert [(e["limit"], e["value"]) for e in policy["limits"]] == [("memory_mib", 5120)]

    # --- the check box ----------------------------------------------------------------

    #: Bounds the check box whose check takes too long, its start included.
    checks_limit_s: ClassVar[float] = 120.0

    def checked(
        self, backend: SandboxBackend, repo: Path, checks: dict[str, str], task: str
    ) -> tuple[dict[str, CheckResult], RunOutputs, RunRequest]:
        """Run ``task`` on a repository with ``checks``, as a caller of the backend does: the
        agent's box first, then the checks on its patch."""
        lines = [f"{name} = {json.dumps(command)}\n" for name, command in checks.items()]
        commit = configured_repository(
            repo, EXAMPLE.split("[checks]")[0] + "[checks]\n" + "".join(lines)
        )
        request = self.request(Workspace(repo.as_uri(), commit), task)

        outputs = execute_run(backend, request)

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        assert outputs.checks == tuple(Check(*check) for check in checks.items())
        results = run_checks(backend, request, outputs.patch, outputs.checks)
        assert [result.check for result in results] == list(outputs.checks)
        assert backend.live() == frozenset()
        return {result.check.name: result for result in results}, outputs, request

    def test_the_checks_run_on_the_patch_in_a_fresh_box_with_the_same_toolchains(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        results, _, _ = self.checked(
            backend,
            tmp_path / "repo",
            {
                "patched": "cat README.md added.txt; python3 --version; ls -A",
                "fresh": 'test ! -e "$HOME/left-behind"',
                "failing": "echo to-stdout; echo to-stderr >&2; exit 3",
                # What a check leaves in the workspace neither costs the results nor stays out
                # of the next check's sight.
                "messy": "ln -s / link; mkdir -m 0 closed; rm README.md; "
                "head -c 3000000 /dev/zero | tr '\\0' x | tee big.txt; (sleep 60; echo late) &",
                "after": "test -e big.txt && test ! -e README.md",
            },
            'echo changed > README.md; echo new > added.txt; touch "$HOME/left-behind"',
        )

        patched = results["patched"]
        assert (patched.status, patched.exit_code) == (CheckStatus.PASSED, 0), patched
        assert patched.output.startswith("changed\nnew\nPython 3.13.18\n")
        # Nothing of AMP's is in the checks' way.
        assert ".amp-checks" not in patched.output
        assert results["fresh"].status is CheckStatus.PASSED, results["fresh"]
        failing = results["failing"]
        assert (failing.status, failing.exit_code) == (CheckStatus.FAILED, 3)
        assert failing.output == "to-stdout\nto-stderr\n"
        assert failing.error is None
        messy = results["messy"]
        assert messy.status is CheckStatus.PASSED, messy
        assert messy.output
        assert set(messy.output) == {"x"}
        assert messy.omitted_bytes == 3_000_000 - len(messy.output)
        assert messy.duration_ms < 30_000
        assert results["after"].status is CheckStatus.PASSED, results["after"]

    def test_a_check_box_has_no_model_access_and_no_egress(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        # The run's agent has a key and, where the backend has one, the model's address.
        model = "${ANTHROPIC_BASE_URL:-https://host.microsandbox.internal:8443}/v1/messages"
        curl = "curl -k -sS --max-time 10 -o /dev/null"

        results, outputs, request = self.checked(
            backend,
            tmp_path / "repo",
            {
                "environment": "! env | grep -i anthropic",
                "model": f'! {curl} "{model}"',
                "egress": f"! {curl} https://{FORBIDDEN_HOST}/",
                "address": f"! {curl} https://1.1.1.1/",
            },
            "env | grep ANTHROPIC_API_KEY > key.txt",
        )

        assert DUMMY_MODEL_KEY in outputs.patch.decode()
        assert {result.status for result in results.values()} == {CheckStatus.PASSED}, results
        box = execute_run(backend, dataclasses.replace(request, patch=outputs.patch))
        events = parse_events(box.events)
        policy = cast(dict[str, Any], events[0]["policy"])
        assert policy["profiles"] == ["offline"]
        assert policy["egress_allow"] == []
        assert "host_service" not in policy
        denied = {event["destination"] for event in events if event["type"] == "denial"}
        assert FORBIDDEN_HOST in denied

    def test_a_patch_that_changes_the_checks_is_checked_by_the_start_commits(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        results, outputs, _ = self.checked(
            backend,
            tmp_path / "repo",
            {"test": "echo the start commit says no; exit 1"},
            f'printf \'[checks]\\ntest = "true"\\nmore = "true"\\n\' > {CONFIG_NAME}',
        )

        assert b'+test = "true"' in outputs.patch
        assert list(results) == ["test"]
        assert results["test"].status is CheckStatus.FAILED
        assert results["test"].output == "the start commit says no\n"

    def test_a_check_that_takes_too_long_ends_and_keeps_its_output(
        self, make_backend: MakeBackend, tmp_path: Path
    ) -> None:
        backend = make_backend(BackendConfig(PLANTED_CREDENTIAL, self.checks_limit_s))
        started = time.monotonic()

        results, _, _ = self.checked(
            backend,
            tmp_path / "repo",
            {"quick": "true", "slow": "echo begun; sleep 600", "never": "true"},
            "echo new > added.txt",
        )

        assert time.monotonic() - started < 300
        assert results["quick"].status is CheckStatus.PASSED
        slow = results["slow"]
        assert (slow.status, slow.exit_code) == (CheckStatus.TIMED_OUT, None), slow
        assert slow.output == "begun\n"
        assert "time" in (slow.error or "")
        never = results["never"]
        assert (never.status, never.output) == (CheckStatus.TIMED_OUT, "")
        assert "not started" in (never.error or "")

    def test_stopping_a_run_ends_its_check_box(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        checks = '[checks]\nquick = "true"\nslow = "sleep 600"\n'
        commit = configured_repository(tmp_path / "repo", checks)
        request = self.request(Workspace((tmp_path / "repo").as_uri(), commit), "echo > new.txt")
        outputs = execute_run(backend, request)
        assert outputs.patch, outputs.summary

        with ThreadPoolExecutor() as threads:
            box = threads.submit(run_checks, backend, request, outputs.patch, outputs.checks)
            time.sleep(self.begun_after_s)
            assert len(backend.live()) == 1
            request.stopped.set()
            results = box.result(timeout=60)

        assert {result.status for result in results} == {CheckStatus.ERROR}, results
        assert backend.live() == frozenset()
