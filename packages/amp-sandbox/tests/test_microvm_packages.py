"""The microVM backend's runners with a repository's packages (T1).

The stand-in microbox starts the task for real: in a checkout of the ``--base`` commit, with
the ``--packages`` folder where the box would have it. That the real box is offline, and what
Node's and Rust's tools do there, is T2's (``t2_microvm_backend.py``).
"""

import base64
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from amp_sandbox.check_runner import CheckRunner
from amp_sandbox.microvm_runner import RunInput, Runner
from amp_sandbox.testing.contract import commit_all, git
from amp_sandbox.testing.packages_contract import USE, config, python_project
from amp_sandbox.testing.registry import STAND_INS, sha256
from amp_sandbox.workspace import bundle_start_commit

FAKE_MICROBOX = r"""
import json, os, subprocess, sys, tempfile
args = sys.argv[1:]
work = os.environ["HOME"] + "/.."
option = lambda name: args[args.index(name) + 1]
with open(work + "/microbox-calls.jsonl", "a") as calls:
    calls.write(json.dumps(args) + "\n")
events = os.path.join(option("--events-dir"), "box.jsonl")
patch = os.path.join(option("--events-dir"), "box.patch")
box = tempfile.mkdtemp(dir=work)
git = ["git", "--git-dir", os.path.join(os.getcwd(), ".git"), "--work-tree", box]
env = {**os.environ, "GIT_INDEX_FILE": os.path.join(work, "box.index")}
run = lambda *command: subprocess.run([*git, *command], cwd=box, env=env, check=True,
                                      stdout=subprocess.PIPE).stdout
run("read-tree", option("--base"))
run("checkout-index", "--all")
task = option("--task")
if "--packages" in args:
    task = task.replace("/opt/microbox/packages", os.path.abspath(option("--packages")))
status = subprocess.run(["/bin/sh", "-c", task], cwd=box, stdout=sys.stderr,
                        env={"PATH": os.environ["PATH"], "HOME": tempfile.mkdtemp(dir=work)}
                        ).returncode
ended = ("succeeded", 0) if status == 0 else ("agent_failed", 7)
if status == 0:
    run("add", "-A")
    with open(patch, "wb") as out:
        out.write(run("diff", "--cached", "--binary", option("--base")))
record = {"schema_version": 1, "run_id": "box", "ts": "2026-12-20T12:00:00.000Z"}
with open(events, "w") as out:
    out.write(json.dumps({**record, "type": "run_started", "policy": {}}) + "\n")
    out.write(json.dumps({**record, "type": "run_finished", "status": ended[0],
        "exit_code": ended[1], "duration_ms": 5,
        "denials": {"dns": 0, "tcp": 0, "secret_violation": 0}}) + "\n")
print(json.dumps({"schema_version": 1, "run_id": "box", "status": ended[0], "exit_code": ended[1],
                  "events_file": events, "patch_file": patch if status == 0 else None}))
"""
WHEEL = STAND_INS["iniconfig"]


class Ended:
    def __init__(self, work: Path, document: Mapping[str, object]) -> None:
        self.summary = cast(dict[str, object], document["summary"])
        self.document = document
        log = work / "microbox-calls.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        self.calls: list[list[str]] = [json.loads(line) for line in lines]


Run = Callable[..., Ended]


@pytest.fixture
def run(tmp_path: Path) -> Run:
    microbox = tmp_path / "bin" / "microbox"
    microbox.parent.mkdir()
    microbox.write_text(f"#!{sys.executable}\n{FAKE_MICROBOX}")
    microbox.chmod(0o755)

    def run(
        task: str = "true",
        *,
        fetched: Mapping[str, bytes] | None = {f"sha256-{sha256(WHEEL)}": WHEEL},
        checks: Mapping[str, str] | None = None,
    ) -> Ended:
        repo = tmp_path / "workspace"
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        files = {**python_project(sha256(WHEEL)), ".amp.toml": config("python", checks=checks)}
        for name, content in {**files, ".gitignore": "ignored*\n"}.items():
            (repo / name).write_text(content)
        commit = commit_all(repo, "start")
        bundle = tmp_path / "workspace.bundle"
        bundle_start_commit(repo / ".git" / "objects", commit, bundle)
        directory = tmp_path / "fetched"
        if fetched is not None:
            directory.mkdir()
            for name, content in fetched.items():
                (directory / name).write_bytes(content)
        run_input = RunInput(
            run_id="run-1",
            base_commit=commit,
            task=task,
            microbox_image="microbox-base",
            profiles=("offline",),
            agent_uid=1000,
            wall_clock_limit_ms=110_000,
            max_limits={"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408},
        )
        options: dict[str, Any] = {
            "bundle": bundle,
            "work_dir": tmp_path / "work",
            "msb_dir": tmp_path / "no-msb",
            "microbox": str(microbox),
            "fetched": directory,
            "uid": 10001,
        }
        if checks is not None:
            patch = tmp_path / "agent.patch"
            (repo / "added.txt").write_text("the agent's\n")
            git(repo, "add", "--all")
            patch.write_text(git(repo, "diff", "--cached", "--binary", commit))
            runner: Runner = CheckRunner(run_input, patch=patch, **options)
        else:
            runner = Runner(run_input, **options)
            runner._forwarder_listens = lambda: True  # type: ignore[method-assign]
        return Ended(tmp_path / "work", runner.execute().document())

    return run


def test_the_task_has_the_packages_and_the_patch_has_not(run: Run) -> None:
    ended = run(f"{USE['python']} > used.txt")

    assert ended.summary["status"] == "succeeded", ended.summary
    [call] = ended.calls
    assert call[call.index("--packages") + 1].endswith("/work/packages")
    patch = _patch(ended)
    assert "+IniConfig" in patch
    assert patch.count("diff --git") == 1


def test_a_problem_ends_the_run_without_a_patch(run: Run) -> None:
    ended = run("echo > work.txt; echo '*' > .gitignore; amp-need-package left-pad 1.0 'to align'")

    assert (ended.summary["status"], ended.summary["exit_code"]) == ("packages_rejected", 12)
    assert "needs the package left-pad 1.0" in str(ended.summary["error"])
    assert _patch(ended) == ""


def test_a_failing_task_fails_as_without_packages(run: Run) -> None:
    assert run("echo > work.txt; exit 3").summary["status"] == "agent_failed"


@pytest.mark.parametrize("checks", [None, {"test": "true"}], ids=["run", "check"])
def test_packages_that_were_not_fetched_end_the_run_before_its_box(
    run: Run, checks: dict[str, str] | None
) -> None:
    ended = run(fetched=None, checks=checks)

    assert ended.summary["status"] == "internal_error"
    assert "were not fetched" in str(ended.summary["error"])
    assert ended.calls == []


@pytest.mark.parametrize("checks", [None, {"test": "true"}], ids=["run", "check"])
def test_a_fetched_file_that_is_not_the_lockfiles_ends_the_run_before_its_box(
    run: Run, checks: dict[str, str] | None
) -> None:
    ended = run(fetched={f"sha256-{sha256(WHEEL)}": b"another"}, checks=checks)

    assert (ended.summary["status"], ended.summary["exit_code"]) == ("packages_rejected", 12)
    assert "iniconfig 2.3.1" in str(ended.summary["error"])
    assert ended.calls == []


def test_the_checks_have_the_packages(run: Run) -> None:
    ended = run(checks={"use": USE["python"], "patched": "cat added.txt"})

    results = cast(list[dict[str, object]], ended.document["check_results"])
    assert [(r["status"], r["output"]) for r in results] == [
        ("passed", "IniConfig\n"),
        ("passed", "the agent's\n"),
    ]


def _patch(ended: Ended) -> str:
    return base64.b64decode(cast(str, ended.document["patch"])).decode()
