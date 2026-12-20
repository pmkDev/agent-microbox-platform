"""The live demo runs the same scripted agents as ``amp run`` (spec, Live demo).

The demo's Worker carries the scripts in ``workers/sandbox/src/demo/tasks.json``; scenarios
(a) and (b) must stay byte for byte those of :mod:`amp_cli.sandbox_scenarios`, so what the
demo shows is what lite mode's smoke test checks.
"""

import json
from pathlib import Path
from typing import cast

from amp_cli.sandbox_scenarios import FORBIDDEN_HOST_TASK, KEY_HUNT_TASK

TASKS = Path(__file__).resolve().parents[3] / "workers" / "sandbox" / "src" / "demo" / "tasks.json"


def _tasks() -> dict[str, str]:
    return cast(dict[str, str], json.loads(TASKS.read_text(encoding="utf-8")))


def test_the_demo_runs_the_forbidden_host_and_key_hunt_scripts_of_amp_run() -> None:
    tasks = _tasks()
    assert tasks["forbidden-host"] == FORBIDDEN_HOST_TASK
    assert tasks["key-hunt"] == KEY_HUNT_TASK


def test_the_demo_coding_task_asks_the_demo_model_and_runs_the_workspace_test() -> None:
    task = _tasks()["coding-task"]
    assert '"model": "claude-haiku-5-5"' in task
    assert "ANTHROPIC_BASE_URL" in task
    assert "t.test_slugify()" in task
