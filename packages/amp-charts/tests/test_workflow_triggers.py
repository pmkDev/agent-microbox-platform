"""When the workflows run (ticket #35): a pull request runs every check once, through
``pull_request``. ``push`` runs only on main, after a merge."""

import importlib
from pathlib import Path
from typing import Any

import pytest

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"

#: The workflows whose jobs the ruleset of main requires.
REQUIRED = ("ci", "t2-setup", "t2-container-backend", "t2-microvm-backend")


def _triggers(name: str) -> dict[str, Any]:
    loaded: dict[Any, Any] = yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8"))
    # YAML 1.1 reads the key `on` as true.
    triggers: Any = loaded.get("on", loaded.get(True))
    # `on: push` and `on: [push]` cannot name a branch: write the mapping.
    assert hasattr(triggers, "items"), f"{name}.yml: `on` is not a mapping"
    return triggers


ALL = sorted(path.stem for path in WORKFLOWS.glob("*.y*ml"))


@pytest.mark.parametrize("name", ALL)
def test_a_push_runs_a_workflow_only_on_main(name: str) -> None:
    triggers = _triggers(name)
    if "push" not in triggers:
        return
    push: dict[str, Any] = triggers["push"] or {}

    # Without `branches`, or with `tags`, a push elsewhere would start the workflow too.
    assert push.get("branches") == ["main"]
    assert "tags" not in push


@pytest.mark.parametrize("name", REQUIRED)
def test_a_required_check_runs_on_every_pull_request_and_on_main(name: str) -> None:
    triggers = _triggers(name)

    # A path filter would leave a required check pending on the pull requests it leaves out.
    assert triggers["pull_request"] is None
    assert triggers["push"] == {"branches": ["main"]}
