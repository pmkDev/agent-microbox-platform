"""The platform run of ``t2-setup`` (ticket #77): ``uv`` is installed before the first step
that uses it, whether or not the run renders evidence (``.github/t2/changes.py``)."""

import importlib
import re
from pathlib import Path
from typing import Any

import pytest
from amp_eval.testing.github_expressions import evaluate

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = "needs.setup-changes.outputs.evidence"

LITE_MODEL_PATH = "A lite sandbox's model call passes the PII service and the key proxy"
RENDER = "Evidence: the setup recording and the platform shots"
KILL_SWITCH = "amp kill halts the platform, amp kill --release resumes it"


def _runs(step: dict[str, Any], evidence: str) -> bool:
    """Whether the step runs in a job in which no step has failed."""
    condition = step.get("if", "always()")
    if condition in ("always()", "failure()"):
        return condition == "always()"
    return evaluate(condition, {EVIDENCE: evidence})


def _uses_uv(commands: str) -> bool:
    """Whether these shell commands, or a script of the repository they name, call ``uv``."""
    scripts = [ROOT / name for name in re.findall(r"[\w./-]+\.sh\b", commands)]
    texts = [commands, *(script.read_text("utf-8") for script in scripts if script.is_file())]
    return any(re.search(r"^[^#\n]*\buv (run|sync|export)\b", text, re.MULTILINE) for text in texts)


@pytest.mark.parametrize(
    ("evidence", "users"),
    [
        ("true", [RENDER, LITE_MODEL_PATH, KILL_SWITCH]),
        ("false", [LITE_MODEL_PATH, KILL_SWITCH]),
        # The look at the changes broke: everything runs.
        ("", [RENDER, LITE_MODEL_PATH, KILL_SWITCH]),
    ],
)
def test_uv_is_installed_before_the_first_step_that_uses_it(
    evidence: str, users: list[str]
) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/t2-setup.yml").read_text("utf-8"))
    installed = False
    used: list[str] = []
    for step in workflow["jobs"]["setup-teardown-run"]["steps"]:
        if not _runs(step, evidence):
            continue
        if step.get("uses", "").startswith("astral-sh/setup-uv@"):
            installed = True
        elif _uses_uv(step.get("run", "")):
            assert installed, f"no uv yet for the step: {step['name']}"
            used.append(step["name"])

    assert used == users
