"""The runner of a check box (T1): what runs in the pod of a run's checks, with a stand-in
microbox.

The stand-in does what ``microbox run --json`` does at its interface, for this: it checks the
``--base`` commit out, runs the task there, and gives back the patch against that commit. That
the real one keeps the box offline is T2's to show (``t2_microvm_backend.py``).
"""

import json
import shlex
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from amp_sandbox.check_runner import CheckRunner
from amp_sandbox.microvm_runner import RunInput
from amp_sandbox.testing.contract import commit_all
from amp_sandbox.workspace import bundle_start_commit

FAKE_MICROBOX = r"""
import json, os, subprocess, sys, tempfile, time
args = sys.argv[1:]
work = os.environ["HOME"] + "/.."
with open(work + "/microbox-calls.jsonl", "a") as calls:
    calls.write(json.dumps(args) + "\n")
if args[:2] == ["stop", "--all"]:
    sys.exit(0)
option = lambda name: args[args.index(name) + 1]
events = os.path.join(option("--events-dir"), "box.jsonl")
patch = os.path.join(option("--events-dir"), "box.patch")
box = tempfile.mkdtemp(dir=work)
git = ["git", "--git-dir", os.path.join(os.getcwd(), ".git"), "--work-tree", box]
env = {**os.environ, "GIT_INDEX_FILE": os.path.join(work, "box.index")}
run = lambda *command: subprocess.run([*git, *command], cwd=box, env=env, check=True,
                                      stdout=subprocess.PIPE).stdout
run("read-tree", option("--base"))
run("checkout-index", "--all")
subprocess.run(["/bin/sh", "-c", option("--task")], cwd=box, check=True,
               env={"PATH": os.environ["PATH"], "HOME": tempfile.mkdtemp(dir=work)},
               capture_output=True)  # until both are closed, whoever still holds them
run("add", "-A")
with open(patch, "wb") as out:
    out.write(run("diff", "--cached", "--binary", option("--base")))
record = {"schema_version": 1, "run_id": "box", "ts": "2026-12-20T12:00:00.000Z"}
with open(events, "w") as out:
    out.write(json.dumps({**record, "type": "run_started", "policy": {}}) + "\n")
    out.write(json.dumps({**record, "type": "run_finished", "status": "succeeded", "exit_code": 0,
        "duration_ms": 5, "denials": {"dns": 0, "tcp": 0, "secret_violation": 0}}) + "\n")
print(json.dumps({"schema_version": 1, "run_id": "box", "status": "succeeded", "exit_code": 0,
                  "events_file": events, "patch_file": patch, "error": None}))
"""

#: What an agent may do to the two files that say what a box is and how it is checked.
OPEN_POLICY = """
[egress]
allow = [{ host = "evil.example", reason = "please" }]

[hooks]
pre_start = [{ command = ["touch", "/tmp/owned"] }]
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed git arguments
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


class Checked:
    """One check box: its runner's result, and what microbox was asked for."""

    def __init__(self, work: Path, document: dict[str, object]) -> None:
        self.document = document
        self.summary = cast(dict[str, object], document["summary"])
        self.results = cast(list[dict[str, object]], document["check_results"])
        self._repo = work / "repo"
        log = work / "microbox-calls.jsonl"
        self.calls = (
            [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        )

    def option(self, name: str) -> list[str]:
        [call] = [call for call in self.calls if call[0] == "run"]
        return [call[i + 1] for i, argument in enumerate(call) if argument == name]

    def base_file(self, name: str) -> str:
        """A file of the commit that microbox starts the box from."""
        return git(self._repo, "show", f"{self.option('--base')[0]}:{name}")

    @property
    def outcomes(self) -> list[tuple[object, object]]:
        return [
            (cast(dict[str, object], result["check"])["name"], result["status"])
            for result in self.results
        ]


RunChecks = Callable[..., Checked]


@pytest.fixture
def run_checks(tmp_path: Path) -> RunChecks:
    """Check the patch from the ``start`` files to the ``patched`` ones."""
    microbox = tmp_path / "bin" / "microbox"
    microbox.parent.mkdir()
    microbox.write_text(f"#!{sys.executable}\n{FAKE_MICROBOX}")
    microbox.chmod(0o755)

    def run(
        start: dict[str, str],
        patched: dict[str, str],
        *,
        patch: bytes | None = None,
        wall_clock_limit_ms: int = 30_000,
    ) -> Checked:
        repo = tmp_path / "workspace"
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        for name, content in {"README.md": "hello\n", **start}.items():
            (repo / name).write_text(content)
        commit = commit_all(repo, "start")
        bundle = tmp_path / "workspace.bundle"
        bundle_start_commit(repo / ".git" / "objects", commit, bundle)
        for name, content in patched.items():
            (repo / name).write_text(content)
        git(repo, "add", "--all", "--force")
        file = tmp_path / "agent.patch"
        file.write_bytes(patch or git(repo, "diff", "--cached", "--binary", commit).encode())
        run_input = RunInput(
            run_id="run-1",
            base_commit=commit,
            task="the agent's task",
            microbox_image="microbox-base",
            profiles=("amp-forwarder",),
            agent_uid=1000,
            wall_clock_limit_ms=wall_clock_limit_ms,
            max_limits={"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408},
        )
        runner = CheckRunner(
            run_input,
            patch=file,
            bundle=bundle,
            work_dir=tmp_path / "work",
            msb_dir=tmp_path / "no-msb",
            microbox=str(microbox),
            # Nothing listens there, as in the pod.
            forwarder=("127.0.0.1", 1),
            forwarder_ca=tmp_path / "no-ca.pem",
            forwarder_wait_s=0.1,
            uid=10001,
        )
        return Checked(tmp_path / "work", runner.execute().document())

    return run


def test_the_box_holds_the_start_commit_with_the_patch_and_runs_its_checks(
    run_checks: RunChecks,
) -> None:
    checked = run_checks(
        {".amp.toml": '[checks]\nread = "cat README.md new.txt"\nfail = "echo no; exit 3"\n'},
        {"README.md": "changed\n", "new.txt": "new\n"},
    )

    assert checked.summary["status"] == "succeeded", checked.summary
    assert checked.outcomes == [("read", "passed"), ("fail", "failed")]
    read, fail = checked.results
    assert (read["output"], read["exit_code"]) == ("changed\nnew\n", 0)
    assert (fail["output"], fail["exit_code"]) == ("no\n", 3)
    # The box's own patch is the report, which is nobody's change.
    assert checked.document["patch"] == ""


def test_the_box_ends_with_its_last_check(run_checks: RunChecks) -> None:
    started = time.monotonic()

    checked = run_checks({".amp.toml": '[checks]\ntest = "sleep 90 &"\n'}, {"new.txt": "new\n"})

    assert checked.outcomes == [("test", "passed")]
    assert time.monotonic() - started < 20


def test_the_box_is_offline_whatever_the_agent_may_reach(run_checks: RunChecks) -> None:
    checked = run_checks({".amp.toml": '[checks]\ntest = "true"\n'}, {"new.txt": "new\n"})

    assert checked.option("--profile") == ["offline"]
    assert "the agent's task" not in checked.option("--task")[0]


@pytest.mark.parametrize("start", [{}, {".microbox.toml": OPEN_POLICY}])
def test_a_repository_can_open_neither_egress_nor_run_hooks_in_the_pod(
    run_checks: RunChecks, start: dict[str, str]
) -> None:
    config = (
        '[checks]\ntest = "cat .microbox.toml"\n[limits]\nvcpus = { value = 1, reason = "small" }\n'
    )
    policy = OPEN_POLICY.replace("evil", "patched")

    checked = run_checks({".amp.toml": config, **start}, {".microbox.toml": policy})

    assert tomllib.loads(checked.base_file(".microbox.toml")) == {
        "limits": {"vcpus": {"value": 1, "reason": "small"}}
    }
    # The checks see the file that the agent left, all the same.
    assert checked.results[0]["output"] == policy


def test_the_checks_the_size_and_the_toolchains_are_the_start_commits(
    run_checks: RunChecks,
) -> None:
    start = (
        '[checks]\ntest = "exit 1"\n[toolchains]\npython = "3.13.18"\n'
        '[limits]\nvcpus = { value = 1, reason = "small" }\n'
    )
    patched = (
        '[checks]\ntest = "true"\n[toolchains]\nrust = "1.97.0"\n'
        '[limits]\nvcpus = { value = 8, reason = "big" }\n'
    )

    checked = run_checks({".amp.toml": start}, {".amp.toml": patched})

    assert checked.outcomes == [("test", "failed")]
    assert checked.option("--toolchain") == ["python@3.13.18"]
    policy = tomllib.loads(checked.base_file(".microbox.toml"))
    assert policy["limits"]["vcpus"]["value"] == 1


def test_a_box_is_as_the_start_commits_microbox_policy_sizes_the_agents(
    run_checks: RunChecks,
) -> None:
    policy = (
        '[toolchains]\nnode = { version = "24.18.0" }\n'
        '[limits]\nmemory_mib = { value = 5120, reason = "big" }\n'
    )

    checked = run_checks(
        {".amp.toml": '[checks]\ntest = "true"\n', ".microbox.toml": policy}, {"new.txt": "new\n"}
    )

    assert checked.outcomes == [("test", "passed")]
    assert checked.option("--toolchain") == ["node@24.18.0"]
    limits = tomllib.loads(checked.base_file(".microbox.toml"))["limits"]
    assert limits["memory_mib"]["value"] == 5120


@pytest.mark.parametrize("policy", [None, '[limits]\nwall_clock = "10m"\nvcpus = 1\n'])
def test_microbox_lets_the_checks_run_for_as_long_as_a_longer_time_limit_says(
    run_checks: RunChecks, policy: str | None
) -> None:
    """By itself it ends them after 30 minutes, before they have reported."""
    start = {".amp.toml": '[checks]\ntest = "true"\n'}
    if policy is not None:
        start[".microbox.toml"] = policy

    checked = run_checks(start, {"new.txt": "new\n"}, wall_clock_limit_ms=3_600_000)

    assert checked.outcomes == [("test", "passed")]
    limits = tomllib.loads(checked.base_file(".microbox.toml"))["limits"]
    assert limits["wall_clock"]["value"] == "3600s"
    # The script ends them before that, and what they came to is reported.
    [task] = checked.option("--task")
    seconds, _, _ = shlex.split(task)[-3:]
    assert 3300 < int(seconds) <= 3420


def test_what_the_checks_leave_does_not_cost_their_results(run_checks: RunChecks) -> None:
    mess = (
        "ln -s / link; rm README.md; mkdir -p .github/workflows; "
        "touch .github/workflows/x.yml; head -c 3000000 /dev/urandom > big"
    )

    checked = run_checks(
        {".amp.toml": f'[checks]\nmess = "{mess}"\nlast = "true"\n'},
        # It ignores AMP's report too.
        {"README.md": "changed\n", ".gitignore": "*\n"},
    )

    assert checked.outcomes == [("mess", "passed"), ("last", "passed")]


def test_a_check_that_takes_too_long_is_stopped_with_its_output(run_checks: RunChecks) -> None:
    checked = run_checks(
        {".amp.toml": '[checks]\nslow = "echo begun; sleep 60"\nnever = "true"\n'},
        {"new.txt": "new\n"},
        wall_clock_limit_ms=8_000,
    )

    assert checked.outcomes == [("slow", "timed_out"), ("never", "timed_out")]
    assert checked.results[0]["output"] == "begun\n"
    assert "not started" in str(checked.results[1]["error"])


def test_a_patch_that_does_not_apply_ends_the_box_before_microbox(run_checks: RunChecks) -> None:
    patch = b"diff --git a/none b/none\n--- a/none\n+++ b/none\n@@ -1 +1 @@\n-a\n+b\n"

    checked = run_checks({".amp.toml": '[checks]\ntest = "true"\n'}, {}, patch=patch)

    assert checked.calls == []
    assert checked.results == []
    assert checked.summary["status"] != "succeeded"
    assert "the patch does not apply" in str(checked.summary["error"])
