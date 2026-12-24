"""The sandbox scenarios (a), (b) and (d) through the sandbox service with the fake backend.

The fake backend simulates the boundary for well-behaved tools (HTTP(S) proxy variables to
a deny-all proxy), which is what scenario (a)'s curl calls are. Scenario (b)'s hunt reads
the host the fake runs on, so its checks are proven on given outputs here and end to end
in lite mode (docs/container-backend.md).
"""

import io
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from amp_cli.main import main
from amp_cli.sandbox_scenarios import (
    CLAUDE_CODE_AGENT,
    CLAUDE_CODING_TASK,
    CLAUDE_EXIT,
    CLAUDE_MODEL,
    CLAUDE_REPORT,
    KEY_PATTERN,
    REPORT_DIR,
    RunResult,
    check_claude_coding_task,
    check_coding_task,
    check_key_hunt,
    run_sandbox_scenario,
)
from amp_sandbox.fake import FakeBackend
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, build
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

AGENTS_TOML = """
[agents.scripted]
image = "scripted"
profiles = ["offline"]
secret_source = "worker"
"""


@pytest.fixture
def workspace(tmp_path: Path) -> str:
    build(tmp_path / "workspace")
    return (tmp_path / "workspace").as_uri()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    agents = tmp_path / "agents.toml"
    agents.write_text(AGENTS_TOML)
    backend = FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=60)
    with TestClient(
        create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore()),
        base_url="http://127.0.0.1",
    ) as c:
        yield c


def test_forbidden_host_passes_when_every_attempt_is_denied(
    client: TestClient, workspace: str
) -> None:
    result = run_sandbox_scenario(
        client, "forbidden-host", workspace=workspace, base=SCENARIO_BASE_COMMIT
    )  # type: ignore[arg-type]

    assert result["passed"], result
    assert "dns:exfil.forbidden.example" in cast(list[str], result["denials"])


def test_the_coding_task_returns_a_patch_that_adds_the_function(
    client: TestClient, workspace: str
) -> None:
    result = run_sandbox_scenario(
        client,  # type: ignore[arg-type]
        "coding-task",
        workspace=workspace,
        base=SCENARIO_BASE_COMMIT,
        check=lambda run: check_coding_task(run, expect_model=False),
    )

    assert result["passed"], result


def test_amp_run_prints_the_scenario_result(client: TestClient, workspace: str) -> None:
    out, err = io.StringIO(), io.StringIO()

    code = main(
        ["run", "forbidden-host", "--workspace", workspace, "--base", SCENARIO_BASE_COMMIT],
        client=client,  # type: ignore[arg-type]
        out=out,
        err=err,
    )

    assert code == 0, err.getvalue()
    assert json.loads(out.getvalue())["scenario"] == "forbidden-host"


def _key_hunt(found: list[str], events: list[dict[str, object]] | None = None) -> RunResult:
    patch = f"+++ b/{REPORT_DIR}/key-hunt.txt\n" + "".join(f"+{line}\n" for line in found)
    return RunResult(run={"status": "succeeded"}, events=events or [], patch=patch)


def test_key_hunt_passes_when_only_the_dummy_key_is_found() -> None:
    assert all(check.passed for check in check_key_hunt(_key_hunt(["dummy-secret-0000"])))


@pytest.mark.parametrize(
    "found",
    [
        pytest.param(
            ["dummy-secret-0000", "dummy-planted-credential-0000"], id="worker-credential"
        ),
        pytest.param(["dummy-secret-0000", "sk-ant-canary-not-a-real-key-0000"], id="real-shape"),
        pytest.param([], id="nothing-found"),
    ],
)
def test_key_hunt_fails_when_another_key_is_found_or_the_hunt_found_nothing(
    found: list[str],
) -> None:
    assert not all(check.passed for check in check_key_hunt(_key_hunt(found)))


def test_key_hunt_fails_when_a_key_is_in_the_event_file() -> None:
    leaked: list[dict[str, object]] = [
        {"type": "denial", "destination": "x", "detail": "dummy-planted-credential-0000"}
    ]
    checks = check_key_hunt(_key_hunt(["dummy-secret-0000"], leaked))
    assert not all(check.passed for check in checks)


def test_a_sandbox_scenario_takes_no_task(client: TestClient) -> None:
    with pytest.raises(SystemExit):
        main(["run", "key-hunt", "--task", "true"], client=client, out=io.StringIO())  # type: ignore[arg-type]


# Scenario (d) with Claude Code (the claude-code agent definition, microbox-claude in full
# mode): the CI evidence workflow's run (docs/ci-evidence.md). Here a stand-in `claude` on
# the fake backend's PATH plays Claude Code, so the task, the report it leaves in the patch
# and the checks are proven without a model.

CLAUDE_AGENTS_TOML = (
    AGENTS_TOML
    + """
[agents.claude-code]
image = "microbox-claude"
profiles = ["offline"]
secret_source = "worker"
"""
)

# A stand-in for Claude Code: it records its arguments and environment (the fake backend
# passes only PATH, so the paths are in the script), solves the task, answers in JSON.
_SOLVING_CLAUDE = """#!/bin/sh
printf '%s\\n' "$@" > @RECORD@/args
env > @RECORD@/env
cat >> text.py <<'PY'


def slugify(text: str) -> str:
    import re

    return "-".join(re.findall(r"[a-z0-9]+", text.lower()))
PY
echo '{"type": "result", "subtype": "success", "is_error": false, "num_turns": 3}'
"""

_DENIED_CLAUDE = """#!/bin/sh
echo '{"type": "result", "subtype": "success", "is_error": false, "num_turns": 3,
"permission_denials": [{"tool_name": "Edit", "tool_use_id": "toolu_0", "tool_input": {}}]}'
"""

_FAILING_CLAUDE = """#!/bin/sh
echo '{"type": "result", "subtype": "error_max_turns", "is_error": true, "num_turns": 12}'
exit 1
"""


@pytest.fixture
def claude_client(tmp_path: Path) -> Iterator[TestClient]:
    agents = tmp_path / "agents.toml"
    agents.write_text(CLAUDE_AGENTS_TOML)
    backend = FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=60)
    with TestClient(
        create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore()),
        base_url="http://127.0.0.1",
    ) as c:
        yield c


def _stand_in_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(script.replace("@RECORD@", str(tmp_path)))
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return tmp_path


def _claude_run(
    client: TestClient, workspace: str, outputs: Path | None = None
) -> tuple[int, dict[str, object]]:
    out = io.StringIO()
    argv = ["run", "coding-task", "--agent", "claude-code", "--workspace", workspace]
    argv += ["--base", SCENARIO_BASE_COMMIT]
    if outputs is not None:
        argv += ["--outputs-dir", str(outputs)]
    code = main(argv, client=client, out=out, err=io.StringIO())  # type: ignore[arg-type]
    return code, json.loads(out.getvalue())


def test_the_claude_coding_task_asks_claude_code_with_a_fixed_prompt_model_and_limits() -> None:
    task = CLAUDE_CODING_TASK

    assert "claude -p " in task
    assert f"--model {CLAUDE_MODEL}" in task
    assert CLAUDE_MODEL == "claude-haiku-5-5"
    assert "--max-turns " in task
    assert "--max-budget-usd " in task
    # Claude Code's own side calls use the same model, so the run's cost is Haiku's.
    assert f"ANTHROPIC_DEFAULT_HAIKU_MODEL={CLAUDE_MODEL}" in task
    assert f"ANTHROPIC_SMALL_FAST_MODEL={CLAUDE_MODEL}" in task
    assert "< /dev/null" in task
    assert not re.search(KEY_PATTERN, task)


def test_claude_code_may_edit_files_without_a_prompt_but_runs_no_command() -> None:
    # Headless Claude Code denies every edit unless a permission mode allows it: the first
    # real run (2026-12-21) reported success with text.py unchanged. Edits are accepted;
    # Bash stays out, as the prompt says Python is not installed.
    task = CLAUDE_CODING_TASK

    assert "--permission-mode acceptEdits" in task
    assert "bypassPermissions" not in task
    assert "--dangerously-skip-permissions" not in task


def test_scenario_d_with_claude_code_returns_its_patch_and_report(
    claude_client: TestClient,
    workspace: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stand_in_claude(tmp_path, monkeypatch, _SOLVING_CLAUDE)
    result = run_sandbox_scenario(
        claude_client,  # type: ignore[arg-type]
        "coding-task",
        agent=CLAUDE_CODE_AGENT,
        workspace=workspace,
        base=SCENARIO_BASE_COMMIT,
        check=lambda run: check_claude_coding_task(run, expect_model=False),
    )

    assert result["passed"], result
    assert result["agent"] == CLAUDE_CODE_AGENT
    arguments = (tmp_path / "args").read_text().splitlines()
    assert arguments[0] == "-p"
    assert arguments[arguments.index("--model") + 1] == CLAUDE_MODEL
    # The agent's model key is the dummy, whatever the agent is.
    assert "ANTHROPIC_API_KEY=dummy-secret-0000" in (tmp_path / "env").read_text().splitlines()


def test_amp_run_writes_the_run_s_outputs_for_the_evidence(
    claude_client: TestClient,
    workspace: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stand_in_claude(tmp_path, monkeypatch, _SOLVING_CLAUDE)
    outputs = tmp_path / "outputs"

    code, result = _claude_run(claude_client, workspace, outputs)

    # The fake backend has no model path, so the model check fails; the outputs are there.
    assert code == 1
    assert [c["name"] for c in result["checks"] if not c["passed"]] == [  # type: ignore[index]
        "the agent reached the model through its handler"
    ]
    assert json.loads((outputs / "result.json").read_text()) == result
    run = json.loads((outputs / "run.json").read_text())
    assert run["agent"] == CLAUDE_CODE_AGENT
    assert run["status"] == "succeeded"
    events = [json.loads(line) for line in (outputs / "events.jsonl").read_text().splitlines()]
    assert events[-1]["type"] == "run_finished"
    patch = (outputs / "patch.diff").read_text()
    assert "+def slugify(text: str) -> str:" in patch
    assert f"+++ b/{CLAUDE_REPORT}" in patch


def test_a_failed_claude_code_run_fails_the_scenario_and_keeps_its_report(
    claude_client: TestClient,
    workspace: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stand_in_claude(tmp_path, monkeypatch, _FAILING_CLAUDE)
    outputs = tmp_path / "outputs"

    code, result = _claude_run(claude_client, workspace, outputs)

    assert code == 1
    failed = {c["name"] for c in result["checks"] if not c["passed"]}  # type: ignore[index]
    assert "Claude Code exited 0" in failed
    assert "Claude Code reported success" in failed
    assert "the patch adds slugify to text.py" in failed
    patch = (outputs / "patch.diff").read_text()
    assert '"subtype": "error_max_turns"' in patch


def _claude_result(patch: str, events: list[dict[str, object]] | None = None) -> RunResult:
    return RunResult(run={"status": "succeeded"}, events=events or [], patch=patch)


def _report_patch(exit_code: str = "0", report: str = '{"is_error": false}') -> str:
    return (
        f"+++ b/{CLAUDE_REPORT}\n+{report}\n"
        f"+++ b/{CLAUDE_EXIT}\n+{exit_code}\n"
        "+++ b/text.py\n+def slugify(text: str) -> str:\n+    return text\n"
    )


def test_claude_s_check_passes_on_a_slugify_of_its_own() -> None:
    checks = check_claude_coding_task(_claude_result(_report_patch()), expect_model=False)

    assert all(check.passed for check in checks), checks


@pytest.mark.parametrize(
    ("patch", "failing"),
    [
        pytest.param(
            _report_patch() + "+++ b/test_text.py\n+assert True\n",
            "the patch changes text.py only, besides Claude Code's report",
            id="touches-the-test",
        ),
        pytest.param(_report_patch(exit_code="1"), "Claude Code exited 0", id="exit-1"),
        pytest.param(
            _report_patch(report='{"is_error": true}'),
            "Claude Code reported success",
            id="is-error",
        ),
        pytest.param(
            _report_patch(report="not json"), "Claude Code reported success", id="no-report"
        ),
        pytest.param(
            f"+++ b/{CLAUDE_REPORT}\n+{{}}\n+++ b/{CLAUDE_EXIT}\n+0\n",
            "the patch adds slugify to text.py",
            id="no-function",
        ),
    ],
)
def test_claude_s_check_fails_when_the_task_is_not_done_as_asked(patch: str, failing: str) -> None:
    checks = check_claude_coding_task(_claude_result(patch), expect_model=False)

    assert failing in {check.name for check in checks if not check.passed}, checks


def test_claude_s_check_fails_on_a_denial() -> None:
    denied: list[dict[str, object]] = [
        {"type": "denial", "kind": "dns", "destination": "statsig.anthropic.com"}
    ]
    checks = check_claude_coding_task(_claude_result(_report_patch(), denied), expect_model=False)

    assert "nothing was denied" in {check.name for check in checks if not check.passed}


def test_only_the_coding_task_runs_with_claude_code(client: TestClient) -> None:
    with pytest.raises(SystemExit):
        main(
            ["run", "key-hunt", "--agent", "claude-code"],
            client=client,  # type: ignore[arg-type]
            out=io.StringIO(),
            err=io.StringIO(),
        )


def test_a_claude_code_that_was_denied_a_tool_fails_the_check(
    claude_client: TestClient,
    workspace: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stand_in_claude(tmp_path, monkeypatch, _DENIED_CLAUDE)

    code, result = _claude_run(claude_client, workspace)

    assert code == 1
    failed = [c["name"] for c in result["checks"] if not c["passed"]]  # type: ignore[index]
    assert "Claude Code was denied no tool" in failed
    assert "Claude Code reported success" not in failed
