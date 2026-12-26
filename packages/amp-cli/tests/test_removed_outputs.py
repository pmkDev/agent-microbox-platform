"""What ``amp`` says of a run whose large outputs were removed, against the sandbox service."""

import io
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from amp_cli.main import main
from amp_common.ids import new_run_id
from amp_sandbox.fake import FakeBackend
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, build
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore, ObjectStore
from starlette.testclient import TestClient

RUN_ID = new_run_id(datetime.now(UTC) - timedelta(days=91))


def service(directory: Path, store: ObjectStore) -> TestClient:
    agents = directory / "agents.toml"
    agents.write_text(
        '[agents.scripted]\nimage = "scripted"\nprofiles = []\nsecret_source = "key-proxy"\n'
    )
    app = create_app(
        agents_file=agents,
        backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
        store=store,
        run_id=lambda: RUN_ID,
        keep_outputs=timedelta(days=90),
        cleanup_interval_s=0.05,
    )
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def store() -> InMemoryObjectStore:
    return InMemoryObjectStore()


@pytest.fixture
def task() -> str:
    return "echo x > x.txt"


@pytest.fixture
def client(tmp_path: Path, store: InMemoryObjectStore, task: str) -> Iterator[TestClient]:
    """The service with one run of ``task``, whose outputs were removed."""
    build(tmp_path / "workspace")
    with service(tmp_path, store) as client:
        body = {
            "agent": "scripted",
            "workspace_repository": (tmp_path / "workspace").as_uri(),
            "base_commit": SCENARIO_BASE_COMMIT,
            "task": task,
        }
        assert client.post("/v1/runs", json=body).status_code == 202
        deadline = time.monotonic() + 20
        while client.get(f"/v1/runs/{RUN_ID}").json()["outputs_removed_at"] is None:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        yield client


def amp(client: TestClient, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), client=client, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_amp_runs_says_when_a_run_s_outputs_were_removed(client: TestClient) -> None:
    removed_at = client.get(f"/v1/runs/{RUN_ID}").json()["outputs_removed_at"]

    _, listed, _ = amp(client, "runs")

    assert listed.startswith(f"{RUN_ID}  succeeded, outputs removed {removed_at}  -  scripted  ")


@pytest.mark.parametrize(
    ("command", "output"), [("follow", "the run's log"), ("branch", "the run's patch")]
)
def test_a_command_that_needs_a_removed_output_says_when_it_went(
    client: TestClient, tmp_path: Path, store: InMemoryObjectStore, command: str, output: str
) -> None:
    removed_at = client.get(f"/v1/runs/{RUN_ID}").json()["outputs_removed_at"]

    code, out, err = amp(client, command, RUN_ID)

    assert (code, out) == (2, "")
    assert f"{output} was removed on {removed_at}" in err
    # Also after a restart of the service, which then no longer has the run.
    with service(tmp_path, store) as later:
        code, out, err = amp(later, command, RUN_ID)
        assert (code, out) == (2, "")
        assert f"removed on {removed_at}" in err


@pytest.mark.parametrize(("task", "status"), [("exit 1", "agent_failed"), ("true", "succeeded")])
def test_amp_branch_says_of_an_old_run_too_that_it_never_had_a_patch(
    client: TestClient, status: str
) -> None:
    code, out, err = amp(client, "branch", RUN_ID)

    assert (code, out) == (2, "")
    assert f"run {RUN_ID} has no patch (status: {status})" in err


def test_amp_state_still_shows_what_the_run_ran_with(client: TestClient) -> None:
    code, out, _ = amp(client, "state", RUN_ID)

    assert code == 0
    assert SCENARIO_BASE_COMMIT in out
