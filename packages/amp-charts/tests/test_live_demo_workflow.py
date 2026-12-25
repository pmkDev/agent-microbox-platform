"""How runs of ``.github/workflows/live-demo.yml`` wait for each other (ticket #90;
docs/live-demo.md, Deployment): a kill switch run waits for no other run and no deploy can
cancel it; a newer deploy replaces an older one that has not started, never one that has;
two deploys never run at the same time. The workflow file is evaluated, and
``.github/live-demo/deploy_queue.py`` is run against a stand-in for ``gh``."""

import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from amp_eval.testing.github_expressions import evaluate

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "live-demo.yml"
SCRIPT = ROOT / ".github" / "live-demo" / "deploy_queue.py"
REPOSITORY = "pmkDev/agent-microbox-platform"


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _context(event: str, action: str = "", ref: str = "refs/heads/main") -> dict[str, str]:
    return {"github.event_name": event, "github.ref": ref, "inputs.action": action}


PUSH = _context("push")
DEPLOY = _context("workflow_dispatch", "deploy")
KILL_SWITCH_ON = _context("workflow_dispatch", "kill-switch-on")
KILL_SWITCH_OFF = _context("workflow_dispatch", "kill-switch-off")


def _jobs(context: dict[str, str]) -> dict[str, dict[str, Any]]:
    """The jobs of a run in which no job fails."""
    return {name: job for name, job in _workflow()["jobs"].items() if evaluate(job["if"], context)}


@pytest.mark.parametrize("context", [KILL_SWITCH_ON, KILL_SWITCH_OFF])
def test_a_kill_switch_run_waits_for_no_other_run(context: dict[str, str]) -> None:
    jobs = _jobs(context)

    assert set(jobs) == {"kill-switch"}
    # A group, the workflow's or the job's, would make it wait for that group's other
    # members, and let a later one replace it.
    assert "concurrency" not in _workflow()
    assert "concurrency" not in jobs["kill-switch"]
    assert "needs" not in jobs["kill-switch"]


@pytest.mark.parametrize("context", [PUSH, DEPLOY])
def test_deploys_run_one_at_a_time_and_the_group_drops_none(
    context: dict[str, str],
) -> None:
    jobs = _jobs(context)

    assert set(jobs) == {"supersede", "deploy"}
    assert jobs["deploy"]["concurrency"] == {
        "group": "live-demo",
        "cancel-in-progress": False,
        # Else the group keeps one pending deploy, and an old one of which only the failed
        # jobs are re-run, past `supersede`, would take a newer one's place.
        "queue": "max",
    }
    # Replacing an older deploy cannot wait for the group the older one may hold.
    assert "concurrency" not in jobs["supersede"]
    assert jobs["deploy"]["needs"] == "supersede"


@pytest.mark.parametrize("action", ["deploy", "kill-switch-on"])
def test_nothing_runs_off_main(action: str) -> None:
    assert _jobs(_context("workflow_dispatch", action, "refs/heads/other")) == {}


def test_only_the_job_without_secrets_can_cancel_runs() -> None:
    workflow = _workflow()
    supersede, deploy = workflow["jobs"]["supersede"], workflow["jobs"]["deploy"]

    assert workflow["permissions"] == {"contents": "read"}
    assert supersede["permissions"] == {"contents": "read", "actions": "write"}
    assert deploy["permissions"] == {"contents": "read", "actions": "read"}
    assert "permissions" not in workflow["jobs"]["kill-switch"]
    assert "environment" not in supersede
    assert "secrets." not in json.dumps(supersede)
    # GitHub's own checkout is the only action next to that token.
    used = [step["uses"].split("@")[0] for step in supersede["steps"] if "uses" in step]
    assert used == ["actions/checkout"]


def test_a_deploy_replaces_older_ones_first_and_looks_for_a_newer_one_once_started() -> None:
    jobs = _workflow()["jobs"]
    [_, cancel] = jobs["supersede"]["steps"]
    checkout, look = jobs["deploy"]["steps"][:2]

    # The whole steps: with `continue-on-error` or an `if`, or without the token, neither
    # would do its work.
    assert cancel == {
        "name": "Cancel older deploys that have not started",
        "env": {"GH_TOKEN": "${{ github.token }}"},
        "run": ".github/live-demo/deploy_queue.py supersede",
    }
    assert checkout["uses"].startswith("actions/checkout@")
    assert look == {
        "name": "Stop if a newer deploy replaces this one",
        "env": {"GH_TOKEN": "${{ github.token }}"},
        "run": ".github/live-demo/deploy_queue.py check",
    }


def test_the_deploy_job_has_the_name_the_script_looks_for() -> None:
    # GitHub's API gives a job's `name`, or its key without one. Under another name a
    # deploy under way would look as if it had not started, and be cancelled.
    assert "name" not in _workflow()["jobs"]["deploy"]


def test_a_change_to_the_script_alone_runs_the_workflow_on_main() -> None:
    # YAML 1.1 reads the key `on` as true.
    triggers: Any = {str(key): value for key, value in _workflow().items()}["True"]

    assert ".github/live-demo/**" in triggers["push"]["paths"]


def test_a_run_started_by_hand_is_named_after_its_action() -> None:
    # The script tells a kill switch run from a deploy by this name. A push has no inputs:
    # an empty name leaves GitHub's own, the commit's title.
    assert _workflow()["run-name"] == "${{ inputs.action }}"


#: A stand-in for gh: GitHub's runs are the file $STATE. A cancelled run ends at once,
#: unless it is `stuck`; every cancelled run is noted. A page of runs holds 100.
GH = """
import json, os, re, sys
path = os.environ["STATE"]
state = json.load(open(path))
arguments = sys.argv[1:]
assert arguments.pop(0) == "api"
post = arguments[:2] == ["--method", "POST"]
if post:
    arguments = arguments[2:]
paginate = arguments[:1] == ["--paginate"]
if paginate:
    arguments = arguments[1:]
url, *lines = arguments
prefix = "repos/pmkDev/agent-microbox-platform/actions/"
assert url.startswith(prefix), url
url = url[len(prefix):]
if url.startswith("workflows/live-demo.yml/runs?"):
    assert not post and "per_page=100" in url
    assert lines == ["--jq", ".workflow_runs[]"]
    for run in state["runs"] if paginate else state["runs"][:100]:
        print(json.dumps(run, ensure_ascii=False))  # as gh prints it
elif found := re.fullmatch(r"runs/(\\d+)/jobs", url):
    assert not post
    [run] = [run for run in state["runs"] if run["id"] == int(found[1])]
    print(json.dumps({"jobs": run["jobs"]}))
elif found := re.fullmatch(r"runs/(\\d+)/cancel", url):
    assert post
    [run] = [run for run in state["runs"] if run["id"] == int(found[1])]
    state["cancelled"].append(run["run_number"])
    if not run.get("stuck"):
        run["status"] = "completed"
    json.dump(state, open(path, "w"))
else:
    sys.exit(f"unexpected: {url}")
"""


def _deploy(number: int, status: str, deploy_job: str | None, **more: Any) -> dict[str, Any]:
    """A push's run; ``deploy_job`` is its deploy job's status, None before GitHub lists it."""
    jobs = [{"name": "supersede", "status": "completed" if deploy_job else "in_progress"}]
    if deploy_job:
        jobs.append({"name": "deploy", "status": deploy_job})
    return {
        "id": 1000 + number,
        "run_number": number,
        "event": "push",
        "display_title": f"A change (#{number})",
        "status": status,
        "jobs": jobs,
        **more,
    }


def _kill_switch(number: int, action: str, status: str) -> dict[str, Any]:
    return {
        "id": 1000 + number,
        "run_number": number,
        "event": "workflow_dispatch",
        "display_title": action,
        "status": status,
        "jobs": [
            {"name": "deploy", "status": "completed"},
            {"name": "kill-switch", "status": status},
        ],
    }


def _queue(
    tmp_path: Path, command: str, own: int, runs: list[dict[str, Any]]
) -> tuple[subprocess.CompletedProcess[str], list[int]]:
    """Run the script as run number ``own``: its result and the runs it cancelled."""
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"runs": runs, "cancelled": []}), encoding="utf-8")
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(f"#!{sys.executable}\n{GH}", encoding="utf-8")
    gh.chmod(0o755)
    # Started as the workflow does, by its own path; its python3 is this one.
    done = subprocess.run(  # noqa: S603
        [str(SCRIPT), command],
        env={
            "PATH": f"{gh.parent}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "STATE": str(state),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_RUN_NUMBER": str(own),
            "DEPLOY_QUEUE_PAUSE_SECONDS": "0",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return done, json.loads(state.read_text(encoding="utf-8"))["cancelled"]


@pytest.mark.parametrize(
    ("status", "deploy_job"),
    [
        ("waiting", "waiting"),  # for the approval
        ("pending", "pending"),  # behind a deploy that is under way
        ("queued", "queued"),  # approved, no runner yet
        ("in_progress", None),  # still replacing older deploys itself
    ],
)
def test_a_newer_deploy_replaces_an_older_one_that_has_not_started(
    tmp_path: Path, status: str, deploy_job: str | None
) -> None:
    runs = [_deploy(8, "in_progress", None), _deploy(7, status, deploy_job)]

    done, cancelled = _queue(tmp_path, "supersede", 8, runs)

    assert done.returncode == 0, done.stderr
    assert cancelled == [7]


def test_an_old_deploy_behind_more_than_a_page_of_runs_is_replaced(tmp_path: Path) -> None:
    done_since = [
        _kill_switch(number, "kill-switch-on", "completed") for number in range(150, 7, -1)
    ]
    runs = [_deploy(151, "in_progress", None), *done_since, _deploy(7, "waiting", "waiting")]

    done, cancelled = _queue(tmp_path, "supersede", 151, runs)

    assert done.returncode == 0, done.stderr
    assert cancelled == [7]


def test_a_line_separator_in_a_commit_message_stops_no_deploy(tmp_path: Path) -> None:
    # U+0085 ends a line for str.splitlines, not for gh, which prints it as it is.
    old = _deploy(6, "completed", "completed", head_commit={"message": "One\u0085Two"})
    runs = [_deploy(8, "in_progress", None), _deploy(7, "waiting", "waiting"), old]

    done, cancelled = _queue(tmp_path, "supersede", 8, runs)

    assert done.returncode == 0, done.stderr
    assert cancelled == [7]


@pytest.mark.parametrize("deploy_job", ["in_progress", "completed"])
def test_a_deploy_under_way_is_not_cancelled(tmp_path: Path, deploy_job: str) -> None:
    runs = [_deploy(8, "in_progress", None), _deploy(7, "in_progress", deploy_job)]

    done, cancelled = _queue(tmp_path, "supersede", 8, runs)

    assert done.returncode == 0, done.stderr
    assert cancelled == []


def test_a_deploy_cancels_no_kill_switch_run(tmp_path: Path) -> None:
    runs: list[dict[str, Any]] = [
        _deploy(9, "in_progress", None),
        _kill_switch(8, "kill-switch-off", "queued"),
        _kill_switch(7, "kill-switch-on", "waiting"),
        # Just created: GitHub lists no jobs yet.
        {**_kill_switch(6, "kill-switch-on", "queued"), "jobs": []},
    ]

    done, cancelled = _queue(tmp_path, "supersede", 9, runs)

    assert done.returncode == 0, done.stderr
    assert cancelled == []


def test_a_deploy_started_by_hand_is_replaced_too(tmp_path: Path) -> None:
    by_hand = _deploy(7, "waiting", "waiting", event="workflow_dispatch", display_title="deploy")

    done, cancelled = _queue(tmp_path, "supersede", 8, [_deploy(8, "in_progress", None), by_hand])

    assert done.returncode == 0, done.stderr
    assert cancelled == [7]


def test_an_older_deploy_that_stays_fails_the_newer_one(tmp_path: Path) -> None:
    # Going on would leave the newer deploy behind the older one's approval, unnoticed.
    runs = [_deploy(8, "in_progress", None), _deploy(7, "waiting", "waiting", stuck=True)]

    done, _ = _queue(tmp_path, "supersede", 8, runs)

    assert done.returncode == 1
    assert "::error::" in done.stderr


@pytest.mark.parametrize("command", ["supersede", "check"])
def test_a_deploy_stops_when_a_newer_one_waits(tmp_path: Path, command: str) -> None:
    # `check` closes the race with an approval: a newer deploy that saw this one waiting
    # existed before this one started, so this one finds it here, before it changes
    # anything. The newer one's cancel can only hit a deploy that stops anyway.
    runs = [
        _deploy(9, "in_progress", None),
        _deploy(8, "in_progress", "in_progress"),
        _deploy(7, "waiting", "waiting"),
    ]

    done, cancelled = _queue(tmp_path, command, 8, runs)

    assert done.returncode == 1
    assert "::error::" in done.stderr
    assert cancelled == []


def test_a_started_deploy_goes_on_when_it_is_the_newest(tmp_path: Path) -> None:
    runs = [
        _kill_switch(10, "kill-switch-on", "waiting"),
        _deploy(9, "completed", "completed"),
        _deploy(8, "in_progress", "in_progress"),
        _deploy(7, "waiting", "waiting"),
    ]

    done, cancelled = _queue(tmp_path, "check", 8, runs)

    assert done.returncode == 0, done.stderr
    assert cancelled == []
