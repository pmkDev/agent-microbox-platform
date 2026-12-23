"""The two slow required checks, ``setup-teardown`` and ``microvm-backend`` (ticket #38): a
pull request that changes only text and images skips their platform run and can still be
merged; everything else, and every doubt, runs it. The check itself is a small job of that
name that judges the run, because GitHub counts a skipped required check as passed."""

import importlib
import subprocess
from pathlib import Path
from typing import Any

import pytest
from amp_eval.testing.github_expressions import evaluate

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"

#: Required check -> its workflow, the job that looks at the changes, the platform run.
CHECKS = {
    "setup-teardown": ("t2-setup", "setup-changes", "setup-teardown-run"),
    "microvm-backend": ("t2-microvm-backend", "microvm-changes", "microvm-backend-run"),
}

pytestmark = pytest.mark.parametrize("check", CHECKS)


def _jobs(check: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """The check's job, the one that looks at the changes, and the platform run."""
    workflow, changes, run = CHECKS[check]
    jobs = yaml.safe_load((WORKFLOWS / f"{workflow}.yml").read_text(encoding="utf-8"))["jobs"]
    assert set(jobs) == {check, changes, run}
    return jobs[check], jobs[changes], jobs[run]


def test_the_changes_are_read_from_the_merge_commit(check: str) -> None:
    _, changes, _ = _jobs(check)
    checkout, step = changes["steps"]

    assert checkout["with"]["fetch-depth"] == 2
    assert step == {"name": "What changed", "id": "changes", "run": ".github/t2/changes.py"}
    assert changes["outputs"]["platform"] == "${{ steps.changes.outputs.platform }}"


@pytest.mark.parametrize(("platform", "runs"), [("true", True), ("false", False), ("", True)])
def test_only_a_plain_false_skips_the_platform_run(check: str, platform: str, runs: bool) -> None:
    _, changes, _ = CHECKS[check]
    _, _, run = _jobs(check)
    # Without a status function GitHub would add `success() &&`, and skip the run when the
    # look at the changes failed.
    assert run["needs"] == changes
    status, _, condition = run["if"].partition(" && ")

    assert status == "!cancelled()"
    assert evaluate(condition, {f"needs.{changes}.outputs.platform": platform}) is runs


@pytest.mark.parametrize(
    ("changes", "platform", "run", "passes"),
    [
        ("success", "true", "success", True),
        ("success", "false", "skipped", True),
        # The look at the changes broke, so the platform ran.
        ("failure", "", "success", True),
        ("success", "true", "failure", False),
        ("success", "true", "cancelled", False),
        # Skipped for any other reason than text and images only.
        ("success", "true", "skipped", False),
        ("success", "", "skipped", False),
        ("failure", "false", "skipped", False),
        ("cancelled", "", "skipped", False),
    ],
)
def test_the_check_passes_only_for_a_good_run_or_a_justified_skip(
    check: str, changes: str, platform: str, run: str, passes: bool
) -> None:
    _, changes_job, run_job = CHECKS[check]
    gate, _, _ = _jobs(check)
    [step] = gate["steps"]

    # The ruleset knows the check by this name.
    assert "name" not in gate
    assert gate["needs"] == [changes_job, run_job]
    assert gate["if"] == "always()"
    assert step["env"] == {
        "CHANGES": f"${{{{ needs.{changes_job}.result }}}}",
        "PLATFORM": f"${{{{ needs.{changes_job}.outputs.platform }}}}",
        "RUN": f"${{{{ needs.{run_job}.result }}}}",
    }
    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", step["run"]],
        env={"CHANGES": changes, "PLATFORM": platform, "RUN": run},
        capture_output=True,
        check=False,
    )
    assert (done.returncode == 0) is passes
