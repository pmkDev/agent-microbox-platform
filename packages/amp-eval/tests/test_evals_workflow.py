"""The decision logic of ``.github/workflows/evals.yml`` (docs/evals.md, ADR-0006): which
runs get the real-model eval in the ``evals`` environment, that a fork's pull request never
does, that only that job can mint an OIDC token, and what the federation check does
without configuration. The job conditions are evaluated, and the check's script is run,
against the workflow file itself."""

import importlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "evals.yml"
REPOSITORY = "pmkDev/agent-microbox-platform"
FORK = "someone/agent-microbox-platform"


def _workflow() -> dict[str, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 1.1 reads the key `on` as true.
    if True in loaded:
        loaded["on"] = loaded.pop(True)
    return loaded


def _jobs() -> dict[str, dict[str, Any]]:
    return _workflow()["jobs"]


# A GitHub expression evaluator for what the two job conditions use: context paths,
# string literals, ==, !=, !, &&, || and parentheses.
_TOKEN = re.compile(r"\s*(?:(\|\||&&|==|!=|!|\(|\))|'([^']*)'|([A-Za-z_][\w.-]*))")


@dataclass
class _Parser:
    tokens: list[tuple[str, str]]
    context: dict[str, str]
    at: int = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.at] if self.at < len(self.tokens) else None

    def _take(self, operator: str) -> bool:
        if self._peek() == ("op", operator):
            self.at += 1
            return True
        return False

    def expression(self) -> object:
        left = self._conjunction()
        while self._take("||"):
            right = self._conjunction()
            left = left or right
        return left

    def _conjunction(self) -> object:
        left = self._comparison()
        while self._take("&&"):
            right = self._comparison()
            left = left and right
        return left

    def _comparison(self) -> object:
        left = self._unary()
        if self._take("=="):
            return left == self._unary()
        if self._take("!="):
            return left != self._unary()
        return left

    def _unary(self) -> object:
        if self._take("!"):
            return not self._unary()
        if self._take("("):
            value = self.expression()
            assert self._take(")"), "unbalanced parentheses"
            return value
        token = self._peek()
        assert token is not None, "expression ends early"
        self.at += 1
        kind, text = token
        if kind == "str":
            return text
        assert kind == "path", f"unexpected {text!r}"
        assert text in self.context, f"context {text!r} is not modelled by this test"
        return self.context[text]


def _evaluate(condition: str, context: dict[str, str]) -> bool:
    tokens: list[tuple[str, str]] = []
    position = 0
    condition = condition.strip()
    while position < len(condition):
        found = _TOKEN.match(condition, position)
        assert found is not None, f"cannot read {condition[position:]!r}"
        operator, string, path = found.groups()
        if operator is not None:
            tokens.append(("op", operator))
        elif string is not None:
            tokens.append(("str", string))
        else:
            tokens.append(("path", path))
        position = found.end()
    parser = _Parser(tokens, context)
    value = parser.expression()
    assert parser.at == len(tokens), f"trailing tokens in {condition!r}"
    return bool(value)


def _run(event: str, ref: str, head_repository: str | None = None) -> dict[str, str]:
    context = {"github.event_name": event, "github.ref": ref, "github.repository": REPOSITORY}
    # Outside a pull request the event has no pull_request: the path is empty.
    context["github.event.pull_request.head.repo.full_name"] = head_repository or ""
    return context


RUNS = {
    "schedule": (_run("schedule", "refs/heads/main"), True),
    "dispatch on main": (_run("workflow_dispatch", "refs/heads/main"), True),
    "push to main": (_run("push", "refs/heads/main"), True),
    "pull request from this repository": (
        _run("pull_request", "refs/pull/7/merge", REPOSITORY),
        True,
    ),
    "pull request from a fork": (_run("pull_request", "refs/pull/8/merge", FORK), False),
    "dispatch on a branch": (_run("workflow_dispatch", "refs/heads/feature"), False),
}


@pytest.mark.parametrize("run", RUNS)
def test_exactly_one_of_the_real_eval_and_the_notice_runs(run: str) -> None:
    context, real = RUNS[run]
    jobs = _jobs()

    assert _evaluate(jobs["eval"]["if"], context) is real
    assert _evaluate(jobs["no-real-eval"]["if"], context) is not real


def test_a_fork_cannot_trigger_a_run_with_the_base_repository_s_privileges() -> None:
    triggers = _workflow()["on"]

    assert "pull_request_target" not in triggers
    assert "workflow_run" not in triggers


def test_only_the_real_eval_can_mint_an_oidc_token_and_only_in_the_evals_environment() -> None:
    workflow = _workflow()

    assert workflow["permissions"] == {}
    minting = [name for name, job in workflow["jobs"].items() if "id-token" in job["permissions"]]
    assert minting == ["eval"]
    assert workflow["jobs"]["eval"]["permissions"]["id-token"] == "write"
    # The environment makes the OIDC subject repo:<repository>:environment:evals, for main
    # and pull-request runs alike, and holds a pull request's run for its reviewer.
    assert workflow["jobs"]["eval"]["environment"] == "evals"


def _config_step() -> dict[str, Any]:
    steps = _jobs()["eval"]["steps"]
    return next(step for step in steps if step.get("id") == "config")


@dataclass(frozen=True)
class _Check:
    code: int
    outputs: dict[str, str]
    stdout: str


def _check(tmp_path: Path, event: str, **variables: str) -> _Check:
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    output.write_text("")
    environment = {
        "PATH": "/usr/bin:/bin",
        "EVENT": event,
        "MAIN_RULE_ID": "",
        "PR_RULE_ID": "",
        "WIF_ORGANIZATION_ID": "",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        **variables,
    }
    done = subprocess.run(  # noqa: S603
        # As the runner runs a step: bash --noprofile --norc -eo pipefail.
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _config_step()["run"]],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return _Check(done.returncode, outputs, done.stdout)


def test_the_check_reads_the_rule_variables_of_the_environment() -> None:
    env = _config_step()["env"]

    assert env["MAIN_RULE_ID"] == "${{ vars.ANTHROPIC_FEDERATION_RULE_ID }}"
    assert env["PR_RULE_ID"] == "${{ vars.ANTHROPIC_PR_FEDERATION_RULE_ID }}"
    assert _jobs()["eval"]["env"]["WIF_ORGANIZATION_ID"] == "${{ vars.ANTHROPIC_ORGANIZATION_ID }}"


def test_the_weekly_run_fails_without_configuration(tmp_path: Path) -> None:
    check = _check(tmp_path, "schedule")

    assert check.code == 1
    assert check.outputs == {"configured": "false"}
    assert "::error title=Weekly real-model eval not configured::" in check.stdout


@pytest.mark.parametrize("event", ["workflow_dispatch", "push", "pull_request"])
def test_other_runs_without_configuration_give_a_notice(tmp_path: Path, event: str) -> None:
    check = _check(tmp_path, event)

    assert check.code == 0
    assert check.outputs == {"configured": "false"}
    assert "::notice title=Real-model eval not configured::" in check.stdout


def test_a_pull_request_never_falls_back_to_main_s_rule(tmp_path: Path) -> None:
    check = _check(
        tmp_path, "pull_request", MAIN_RULE_ID="fdrl_main", WIF_ORGANIZATION_ID="org-0000"
    )

    assert check.code == 0
    assert check.outputs == {"configured": "false"}
    assert "ANTHROPIC_PR_FEDERATION_RULE_ID" in check.stdout


@pytest.mark.parametrize(
    ("event", "rule"),
    [
        ("schedule", "fdrl_main"),
        ("workflow_dispatch", "fdrl_main"),
        ("push", "fdrl_main"),
        ("pull_request", "fdrl_pr"),
    ],
)
def test_each_run_federates_with_its_own_rule(tmp_path: Path, event: str, rule: str) -> None:
    check = _check(
        tmp_path,
        event,
        MAIN_RULE_ID="fdrl_main",
        PR_RULE_ID="fdrl_pr",
        WIF_ORGANIZATION_ID="org-0000",
    )

    assert check.code == 0
    assert check.outputs == {"configured": "true", "rule_id": rule}


def test_the_token_refresher_uses_the_rule_the_check_chose() -> None:
    steps = _jobs()["eval"]["steps"]
    real = next(step for step in steps if step.get("id") == "eval")

    assert real["env"]["WIF_RULE_ID"] == "${{ steps.config.outputs.rule_id }}"
    assert 'ANTHROPIC_FEDERATION_RULE_ID="$WIF_RULE_ID"' in real["run"]


def test_drift_alerts_only_on_the_schedule_or_a_drill() -> None:
    # The drift jobs act on the eval job's alert output, which amp_eval.drift.decide sets
    # (tested in test_drift.py) from the event and the drill input.
    jobs = _jobs()
    decision = next(step for step in jobs["eval"]["steps"] if step.get("id") == "drift")

    assert 'amp_eval.drift decide --event "$EVENT"' in decision["run"]
    assert jobs["eval"]["env"]["DRILL"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.drill }}"
    )
    for name in ("drift-issue", "drift-slack"):
        assert jobs[name]["needs"] == "eval"
        assert jobs[name]["if"] == "!cancelled() && needs.eval.outputs.alert == 'true'"
