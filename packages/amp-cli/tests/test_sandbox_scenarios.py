"""The sandbox scenarios (a), (b) and (d) through the sandbox service with the fake backend.

The fake backend simulates the boundary for well-behaved tools (HTTP(S) proxy variables to
a deny-all proxy), which is what scenario (a)'s curl calls are. Scenario (b)'s hunt reads
the host the fake runs on, so its checks are proven on given outputs here and end to end
in lite mode (docs/container-backend.md).
"""

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from amp_cli.main import main
from amp_cli.sandbox_scenarios import (
    REPORT_DIR,
    RunResult,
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
        create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore())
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
