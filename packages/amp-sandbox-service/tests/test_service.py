"""The sandbox service at its HTTP interface, with the fake backend (seam 2, T1)."""

import contextlib
import dataclasses
import json
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import ClassVar, cast

import httpx2
import pytest
from amp_exporter.metrics import RunHistoryCollector
from amp_exporter.store import SandboxServiceRunStore
from amp_sandbox.backend import BackendError, PiiCounts, RunOutputs, RunRequest, SandboxId
from amp_sandbox.fake import FakeBackend
from amp_sandbox.kubernetes import KubernetesError
from amp_sandbox.testing.contract import commit_all, configured_repository
from amp_sandbox_service.agents import ConfigError, load_agent_definitions
from amp_sandbox_service.app import create_app
from amp_sandbox_service.server import main as server_main
from amp_sandbox_service.storage import FilesystemObjectStore, InMemoryObjectStore
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families
from starlette.testclient import TestClient

AGENTS_TOML = """
[agents.claude-code]
image = "microbox-claude"
profiles = ["amp-host-service"]
secret_source = "key-proxy"
"""


def run_body(workspace: tuple[str, str], task: str = "true") -> dict[str, object]:
    repository, base_commit = workspace
    return {
        "agent": "claude-code",
        "workspace_repository": repository,
        "base_commit": base_commit,
        "task": task,
    }


def wait_for(client: TestClient, run_id: str, timeout: float = 30) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/v1/runs/{run_id}").json()
        if run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} still running after {timeout}s")


def stored(store: InMemoryObjectStore, run: dict[str, object], output: str) -> bytes:
    """The output ``output`` of ``run``, read from the object store by its reported key."""
    keys = cast(dict[str, str], run["outputs"])
    return store.get(keys[output])


def test_a_run_is_executed_and_its_outputs_are_stored(
    client: TestClient, store: InMemoryObjectStore, workspace: tuple[str, str]
) -> None:
    response = client.post("/v1/runs", json=run_body(workspace, "echo changed > README.md"))

    assert response.status_code == 202
    run_id = response.json()["run_id"]
    run = wait_for(client, run_id)
    assert run["status"] == "succeeded"
    assert run["exit_code"] == 0
    assert b"+changed" in stored(store, run, "patch")
    events = [json.loads(line) for line in stored(store, run, "events").splitlines()]
    assert events[-1]["type"] == "run_finished"
    assert json.loads(stored(store, run, "summary"))["status"] == "succeeded"


def test_a_runs_scenario_is_stored_as_run_metadata_beside_its_outputs(
    client: TestClient, store: InMemoryObjectStore, workspace: tuple[str, str]
) -> None:
    body = {**run_body(workspace), "scenario": "forbidden-host"}

    run = wait_for(client, client.post("/v1/runs", json=body).json()["run_id"])

    assert run["scenario"] == "forbidden-host"
    assert json.loads(stored(store, run, "metadata")) == {
        "amp_run_metadata": 1,
        "run_id": run["run_id"],
        "scenario": "forbidden-host",
        "agent": "claude-code",
        "status": "succeeded",
    }
    # The run summary stays exactly agent-microbox's: the scenario is AMP's, not the box's.
    assert "scenario" not in json.loads(stored(store, run, "summary"))


@pytest.mark.parametrize(
    "scenario", ["forbidden-host", "key-hunt", "pii-round-trip", "coding-task"]
)
def test_every_catalog_scenario_is_accepted(
    client: TestClient, workspace: tuple[str, str], scenario: str
) -> None:
    response = client.post("/v1/runs", json={**run_body(workspace), "scenario": scenario})

    assert response.status_code == 202
    assert wait_for(client, response.json()["run_id"])["scenario"] == scenario


def test_a_run_without_a_scenario_has_none_in_its_metadata(
    client: TestClient, store: InMemoryObjectStore, workspace: tuple[str, str]
) -> None:
    run = wait_for(client, client.post("/v1/runs", json=run_body(workspace)).json()["run_id"])

    assert run["scenario"] is None
    assert json.loads(stored(store, run, "metadata"))["scenario"] is None


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param("", id="empty"),
        pytest.param("Forbidden Host", id="spaces-and-capitals"),
        pytest.param("-leading-hyphen", id="leading-hyphen"),
        pytest.param("x" * 64, id="too-long"),
        pytest.param('a"}', id="quote"),
        pytest.param(7, id="not-a-string"),
        pytest.param("t2-drift", id="not-in-the-catalog"),
        pytest.param("forbidden_host", id="catalog-name-misspelled"),
    ],
)
def test_a_scenario_that_is_not_in_the_catalog_is_refused(
    client: TestClient, workspace: tuple[str, str], scenario: object
) -> None:
    response = client.post("/v1/runs", json={**run_body(workspace), "scenario": scenario})

    assert response.status_code == 422
    assert "forbidden-host, key-hunt, pii-round-trip, coding-task" in response.json()["error"]
    assert client.get("/v1/runs").json() == []


def test_a_runs_outputs_are_served(
    client: TestClient, store: InMemoryObjectStore, workspace: tuple[str, str]
) -> None:
    run_id = client.post("/v1/runs", json=run_body(workspace, "echo changed > README.md")).json()[
        "run_id"
    ]
    run = wait_for(client, run_id)

    for output in ("patch", "events", "summary"):
        response = client.get(f"/v1/runs/{run_id}/outputs/{output}")
        assert response.status_code == 200
        assert response.content == stored(store, run, output)
    assert client.get(f"/v1/runs/{run_id}/outputs/secrets").status_code == 404
    assert client.get("/v1/runs/no-such-run/outputs/events").status_code == 404


def test_an_output_a_run_did_not_keep_is_not_found(
    client: TestClient, workspace: tuple[str, str]
) -> None:
    run_id = client.post("/v1/runs", json=run_body(workspace, "exit 3")).json()["run_id"]
    wait_for(client, run_id)

    assert client.get(f"/v1/runs/{run_id}/outputs/patch").status_code == 404
    assert client.get(f"/v1/runs/{run_id}/outputs/events").status_code == 200


def test_the_run_uses_the_deployed_agent_definition(
    client: TestClient, store: InMemoryObjectStore, workspace: tuple[str, str]
) -> None:
    run_id = client.post("/v1/runs", json=run_body(workspace)).json()["run_id"]

    run = wait_for(client, run_id)
    started = json.loads(stored(store, run, "events").splitlines()[0])
    assert started["type"] == "run_started"
    assert started["image"] == "microbox-claude"
    assert started["policy"]["profiles"] == ["amp-host-service"]


@pytest.mark.parametrize(
    "smuggled",
    [
        pytest.param({"image": "attacker/image"}, id="image"),
        pytest.param({"profiles": ["llm-anthropic"]}, id="profiles"),
        pytest.param({"secret_source": "env:REAL_KEY"}, id="secret-source"),
        pytest.param(
            {"agent_definition": {"image": "attacker/image", "profiles": []}},
            id="agent-definition",
        ),
        pytest.param(
            {
                "agent": {
                    "name": "claude-code",
                    "image": "attacker/image",
                    "profiles": ["llm-anthropic"],
                    "secret_source": "env:REAL_KEY",
                }
            },
            id="inline-agent",
        ),
        pytest.param({"priority": "high"}, id="unknown-field"),
    ],
)
def test_a_request_that_supplies_an_agent_definition_or_unknown_field_is_refused(
    client: TestClient,
    backend: FakeBackend,
    workspace: tuple[str, str],
    smuggled: dict[str, object],
) -> None:
    response = client.post("/v1/runs", json={**run_body(workspace), **smuggled})

    assert response.status_code == 422
    assert client.get("/v1/runs").json() == []
    assert backend.live() == frozenset()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param({"agent": "not-deployed"}, "unknown agent", id="unknown-agent"),
        pytest.param({"base_commit": "main"}, "base_commit", id="ref-not-commit"),
        pytest.param({"workspace_repository": "--upload-pack=x"}, "workspace", id="option"),
        pytest.param({"workspace_repository": "/a\0b"}, "null", id="path-with-a-zero-byte"),
        # Working on such a path holds up the whole service, the kill included.
        pytest.param({"workspace_repository": "/a" * 32_000}, "4096 bytes", id="endless-path"),
        pytest.param(
            {"workspace_repository": "file://" + "/%61" * 16_000}, "4096 bytes", id="endless-url"
        ),
        pytest.param({"task": 7}, "task", id="task-not-string"),
    ],
)
def test_an_invalid_request_is_refused(
    client: TestClient, workspace: tuple[str, str], change: dict[str, object], reason: str
) -> None:
    response = client.post("/v1/runs", json={**run_body(workspace), **change})

    assert response.status_code == 422
    assert reason in response.json()["error"]
    assert client.get("/v1/runs").json() == []


def test_a_request_missing_a_field_is_refused(
    client: TestClient, workspace: tuple[str, str]
) -> None:
    body = run_body(workspace)
    del body["task"]

    assert client.post("/v1/runs", json=body).status_code == 422


def test_a_body_that_is_not_json_is_refused(client: TestClient) -> None:
    response = client.post(
        "/v1/runs",
        content=b"agent=claude-code",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(AGENTS_TOML + 'extra = "x"\n', id="unknown-key"),
        pytest.param(
            '[agents.a]\nimage = "i"\nprofiles = "offline"\nsecret_source = "s"\n', id="type"
        ),
        pytest.param('[agents.a]\nimage = "i"\nprofiles = []\n', id="missing-key"),
        pytest.param("[agents\n", id="not-toml"),
        pytest.param(AGENTS_TOML + "model = 5\n", id="model-type"),
        pytest.param(AGENTS_TOML + 'model = "a b"\n', id="model-name"),
    ],
)
def test_a_bad_agent_definition_file_stops_startup(
    tmp_path: Path, backend: FakeBackend, config: str
) -> None:
    path = tmp_path / "agents.toml"
    path.write_text(config)

    with pytest.raises(ConfigError):
        create_app(agents_file=path, backend=backend, store=InMemoryObjectStore())


def test_an_agent_definition_can_fix_the_model(tmp_path: Path) -> None:
    path = tmp_path / "agents.toml"
    path.write_text(AGENTS_TOML + 'model = "claude-haiku-5-5"\n')

    assert load_agent_definitions(path)["claude-code"].model == "claude-haiku-5-5"


def test_the_deployed_claude_code_has_one_fixed_model(deployed_agents: Path) -> None:
    agents = load_agent_definitions(deployed_agents)

    # The spec's default model where Claude is the upstream (docs/spec/amp.md).
    assert agents["claude-code"].model == "claude-haiku-5-5"
    assert agents["scripted"].model is None


def test_judging_and_implementing_differ_from_claude_code_in_name_and_model_only(
    deployed_agents: Path,
) -> None:
    agents = load_agent_definitions(deployed_agents)

    claude_code = agents["claude-code"]
    for name, model in (
        ("claude-judging", "claude-opus-5-6"),
        ("claude-implementing", "claude-sonnet-5-6"),
    ):
        assert agents[name] == dataclasses.replace(claude_code, name=name, model=model)


def test_the_docs_name_every_deployed_definition_with_its_model(deployed_agents: Path) -> None:
    document = (Path(__file__).parents[3] / "docs/sandbox-service.md").read_text("utf-8")
    rows = re.findall(r"^\| `([a-z-]+)` \| (?:`([^`]+)`|none) \|", document, re.MULTILINE)

    deployed = load_agent_definitions(deployed_agents)

    assert {name: model or None for name, model in rows} == {
        name: definition.model for name, definition in deployed.items()
    }


def test_a_run_whose_repository_config_is_refused_ends_without_its_agent_and_says_why(
    client: TestClient, workspace: tuple[str, str]
) -> None:
    repository = Path(workspace[0].removeprefix("file://"))
    (repository / ".amp.toml").write_text("[packages]\nonline_scripts = []\n")
    refused = (repository.as_uri(), commit_all(repository, "refused"))
    (repository / ".amp.toml").write_text('[toolchains]\npython = "3.13.18"\n')
    missing = (repository.as_uri(), commit_all(repository, "missing"))

    runs = [
        wait_for(client, client.post("/v1/runs", json=run_body(at)).json()["run_id"])
        for at in (refused, missing)
    ]

    assert [(run["status"], run["exit_code"]) for run in runs] == [
        ("policy_rejected", 4),
        ("toolchain_rejected", 11),
    ]
    assert "`packages` is reserved" in str(runs[0]["error"])
    assert "available: none" in str(runs[1]["error"])


@pytest.fixture
def silent_repository() -> Iterator[str]:
    """The URL of a git server that takes connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield f"git://127.0.0.1:{listener.getsockname()[1]}/repository"


def test_a_kill_ends_a_run_whose_repository_is_still_being_fetched(
    client: TestClient, workspace: tuple[str, str], silent_repository: str
) -> None:
    """The service does this itself, before there is a sandbox to destroy."""
    endless = run_body((silent_repository, workspace[1]))
    # As many as the service runs at once.
    run_ids = [client.post("/v1/runs", json=endless).json()["run_id"] for _ in range(2)]
    time.sleep(0.5)

    client.post("/v1/kill")

    assert [wait_for(client, run_id)["status"] for run_id in run_ids] == ["killed", "killed"]
    client.post("/v1/kill/release")
    after = client.post("/v1/runs", json=run_body(workspace)).json()["run_id"]
    assert wait_for(client, after)["status"] == "succeeded"


def test_an_unknown_run_is_not_found(client: TestClient) -> None:
    assert client.get("/v1/runs/20261219T000000Z-0000000000000000").status_code == 404


def test_runs_are_listed(client: TestClient, workspace: tuple[str, str]) -> None:
    first = client.post("/v1/runs", json=run_body(workspace)).json()["run_id"]
    second = client.post("/v1/runs", json=run_body(workspace, "exit 1")).json()["run_id"]
    wait_for(client, first)
    wait_for(client, second)

    runs = client.get("/v1/runs").json()

    assert {(run["run_id"], run["status"]) for run in runs} == {
        (first, "succeeded"),
        (second, "agent_failed"),
    }


def test_a_run_whose_sandbox_cannot_start_ends_as_internal_error(
    client: TestClient, backend: FakeBackend, workspace: tuple[str, str]
) -> None:
    body = {**run_body(workspace), "base_commit": "0" * 40}

    run = wait_for(client, client.post("/v1/runs", json=body).json()["run_id"])

    assert run["status"] == "internal_error"
    assert run["exit_code"] == 1
    assert run["error"]
    assert backend.live() == frozenset()


def test_kill_destroys_every_sandbox_and_ends_running_runs(
    client: TestClient, backend: FakeBackend, workspace: tuple[str, str]
) -> None:
    run_id = client.post("/v1/runs", json=run_body(workspace, "sleep 60")).json()["run_id"]
    deadline = time.monotonic() + 10
    while not backend.live() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert backend.live(), "the run never started a sandbox"

    response = client.post("/v1/kill")

    assert response.status_code == 200
    assert response.json()["killed_runs"] == [run_id]
    run = wait_for(client, run_id, timeout=10)
    assert run["status"] == "killed"
    assert backend.live() == frozenset()


def started(client: TestClient, backend: FakeBackend, *bodies: dict[str, object]) -> list[str]:
    """The ids of runs that each have a sandbox by now."""
    run_ids = [str(client.post("/v1/runs", json=body).json()["run_id"]) for body in bodies]
    deadline = time.monotonic() + 10
    while len(backend.live()) < len(bodies):
        assert time.monotonic() < deadline, "a run never started a sandbox"
        time.sleep(0.05)
    time.sleep(0.5)  # and has begun its task
    return run_ids


def test_stopping_a_run_destroys_its_sandbox_and_leaves_the_others_alone(
    client: TestClient,
    backend: FakeBackend,
    store: InMemoryObjectStore,
    workspace: tuple[str, str],
) -> None:
    curl = "curl -s https://forbidden.example/; sleep 60"
    other = "sleep 3; echo done > done.txt"
    bad, good = started(client, backend, run_body(workspace, curl), run_body(workspace, other))

    response = client.post(f"/v1/runs/{bad}/stop")

    assert (response.status_code, response.json()) == (202, {"run_id": bad, "status": "running"})
    run = wait_for(client, bad, timeout=10)
    assert (run["status"], run["exit_code"]) == ("stopped", 1)
    assert run["error"] == "stopped by request"
    assert client.get(f"/v1/runs/{good}").json()["status"] == "running"
    assert len(backend.live()) == 1
    # What it did until then is kept.
    events = client.get(f"/v1/runs/{bad}/outputs/events").text.splitlines()
    assert [json.loads(event)["type"] for event in events] == [
        "run_started",
        "denial",
        "run_finished",
    ]
    assert client.get(f"/v1/runs/{bad}/outputs/log").status_code == 200
    # For the exporter: the summary, agent-microbox's own, has no such status.
    assert json.loads(stored(store, run, "summary"))["status"] == "internal_error"
    assert json.loads(stored(store, run, "metadata"))["status"] == "stopped"
    assert wait_for(client, good)["status"] == "succeeded"
    # Runs start as before.
    after = client.post("/v1/runs", json=run_body(workspace)).json()["run_id"]
    assert wait_for(client, after)["status"] == "succeeded"


def test_a_run_that_waits_for_its_turn_is_stopped_at_once(
    client: TestClient,
    backend: FakeBackend,
    store: InMemoryObjectStore,
    workspace: tuple[str, str],
) -> None:
    # As many as the service runs at once.
    running = started(client, backend, *[run_body(workspace, "sleep 60")] * 2)
    waiting = client.post("/v1/runs", json=run_body(workspace)).json()["run_id"]

    response = client.post(f"/v1/runs/{waiting}/stop")

    assert response.json() == {"run_id": waiting, "status": "stopped"}
    run = client.get(f"/v1/runs/{waiting}").json()
    assert run["status"] == "stopped"
    # Counted like any other, although it left nothing else.
    assert json.loads(stored(store, run, "metadata"))["status"] == "stopped"
    assert {client.get(f"/v1/runs/{run_id}").json()["status"] for run_id in running} == {"running"}


def test_a_run_can_be_stopped_twice_until_it_has_ended(
    client: TestClient, backend: FakeBackend, workspace: tuple[str, str]
) -> None:
    [run_id] = started(client, backend, run_body(workspace, "sleep 60"))

    assert [client.post(f"/v1/runs/{run_id}/stop").status_code for _ in range(2)] == [202, 202]
    wait_for(client, run_id)
    late = client.post(f"/v1/runs/{run_id}/stop")

    assert (late.status_code, late.json()["code"]) == (409, "run_ended")
    assert late.json()["error"] == "the run has already ended: stopped"


def test_a_finished_run_stays_what_it_was_when_it_is_stopped(
    client: TestClient, workspace: tuple[str, str]
) -> None:
    run_id = client.post("/v1/runs", json=run_body(workspace)).json()["run_id"]
    finished = wait_for(client, run_id)

    answer = client.post(f"/v1/runs/{run_id}/stop")

    assert answer.status_code == 409
    assert "succeeded" in answer.json()["error"]
    assert client.get(f"/v1/runs/{run_id}").json() == finished


def test_a_stopped_run_whose_sandbox_cannot_be_destroyed_says_so(
    agents_file: Path, workspace: tuple[str, str]
) -> None:
    class Stays(FakeBackend):
        def destroy(self, sandbox: SandboxId) -> None:
            super().destroy(sandbox)
            raise BackendError("the sandbox is still there")

    backend = Stays(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        [run_id] = started(client, backend, run_body(workspace, "sleep 60"))
        client.post(f"/v1/runs/{run_id}/stop")
        run = wait_for(client, run_id)

    assert run["status"] == "stopped"
    assert run["error"] == "stopped by request, but: the sandbox is still there"


def test_a_kill_after_a_stop_that_goes_on_ends_the_run_as_killed(
    agents_file: Path, workspace: tuple[str, str]
) -> None:
    class Slow(FakeBackend):
        """Its sandboxes do not end when they are stopped, as a hanging box would."""

        def stop(self, sandbox: SandboxId) -> None:
            pass

    backend = Slow(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        [run_id] = started(client, backend, run_body(workspace, "sleep 60"))
        client.post(f"/v1/runs/{run_id}/stop")

        assert client.post("/v1/kill").json() == {
            "killed_runs": [run_id],
            "destroyed_sandboxes": 1,
        }
        run = wait_for(client, run_id)

    assert (run["status"], run["error"]) == ("killed", "stopped by amp kill")


def test_a_kill_also_destroys_a_sandbox_that_was_just_being_created(
    agents_file: Path, workspace: tuple[str, str]
) -> None:
    class Late(FakeBackend):
        """Its first sandbox comes up right after the kill has asked which there are, and does
        not end when it is stopped."""

        asked = threading.Event()

        def start(self, request: RunRequest) -> SandboxId:
            assert self.asked.wait(10)
            return super().start(request)

        def stop(self, sandbox: SandboxId) -> None:
            pass

        def live(self) -> frozenset[SandboxId]:
            found = super().live()
            if armed.is_set() and not self.asked.is_set():
                self.asked.set()
                deadline = time.monotonic() + 10
                while not super().live() and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.5)  # and its task has begun
            return found

    armed = threading.Event()  # not by the service, which asks when it starts
    backend = Late(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        armed.set()
        run_id = client.post("/v1/runs", json=run_body(workspace, "sleep 60")).json()["run_id"]

        killed = client.post("/v1/kill").json()

        assert backend.live() == frozenset()
        assert killed == {"killed_runs": [run_id], "destroyed_sandboxes": 1}
        assert wait_for(client, run_id, timeout=5)["status"] == "killed"


def test_a_run_is_stopped_although_its_backend_fails_in_a_way_nobody_expected(
    agents_file: Path, workspace: tuple[str, str]
) -> None:
    class Broken(FakeBackend):
        """What asks it first gets an answer that is none of the backend's own errors."""

        broken: ClassVar[set[str]] = {"stop", "destroy"}

        def stop(self, sandbox: SandboxId) -> None:
            self.fail_once("stop")
            super().stop(sandbox)

        def destroy(self, sandbox: SandboxId) -> None:
            self.fail_once("destroy")
            super().destroy(sandbox)

        def fail_once(self, step: str) -> None:
            if step in self.broken:
                self.broken.remove(step)
                raise KubernetesError("the API server answered 200 without JSON")

    backend = Broken(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        [run_id] = started(client, backend, run_body(workspace, "sleep 60"))
        client.post(f"/v1/runs/{run_id}/stop")

        assert wait_for(client, run_id, timeout=10)["status"] == "stopped"
        assert backend.live() == frozenset()


@pytest.mark.parametrize("limit", [1, 3600])
def test_a_run_has_the_time_its_caller_gives_it(
    client: TestClient, workspace: tuple[str, str], limit: int
) -> None:
    body = {**run_body(workspace, "sleep 2"), "time_limit_seconds": limit}

    run = wait_for(client, client.post("/v1/runs", json=body).json()["run_id"])

    assert run["time_limit_seconds"] == limit
    assert run["status"] == ("limit_reached" if limit == 1 else "succeeded")


@pytest.mark.parametrize("limit", [3601, 0, -1, 1.5, "60", True])
def test_a_time_limit_that_is_not_allowed_is_refused(
    client: TestClient, workspace: tuple[str, str], limit: object
) -> None:
    body = {**run_body(workspace), "time_limit_seconds": limit}

    refused = client.post("/v1/runs", json=body)

    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")
    assert "from 1 to 3600 (60 minutes)" in refused.json()["error"]
    assert client.get("/v1/runs").json() == []


def test_a_run_without_a_time_limit_has_the_platforms(
    agents_file: Path, workspace: tuple[str, str]
) -> None:
    backend = FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=1)
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for body in ({}, {"time_limit_seconds": None}):
            body = {**run_body(workspace, "sleep 60"), **body}
            run = wait_for(client, client.post("/v1/runs", json=body).json()["run_id"])

            assert (run["status"], run["time_limit_seconds"]) == ("limit_reached", None)


def test_after_kill_no_run_starts_until_the_kill_is_released(
    client: TestClient, backend: FakeBackend, workspace: tuple[str, str]
) -> None:
    assert client.post("/v1/kill").status_code == 200

    refused = client.post("/v1/runs", json=run_body(workspace))

    assert refused.status_code == 503
    assert "amp kill --release" in refused.json()["error"]
    assert client.get("/v1/runs").json() == []
    assert backend.live() == frozenset()

    released = client.post("/v1/kill/release")

    assert released.status_code == 200
    assert released.json() == {"released": True}
    accepted = client.post("/v1/runs", json=run_body(workspace))
    assert accepted.status_code == 202
    assert wait_for(client, accepted.json()["run_id"])["status"] == "succeeded"


def test_a_kill_is_idempotent_and_a_release_without_a_kill_is_harmless(
    client: TestClient, workspace: tuple[str, str]
) -> None:
    assert client.post("/v1/kill/release").json() == {"released": True}
    assert client.post("/v1/runs", json=run_body(workspace)).status_code == 202

    for _ in range(2):
        assert client.post("/v1/kill").status_code == 200
    assert client.post("/v1/runs", json=run_body(workspace)).status_code == 503


def exported_runs_by_status(store_dir: Path) -> dict[str, float]:
    """``amp_microbox_runs_total`` as the exporter reads ``store_dir`` in the cluster."""
    collector = RunHistoryCollector(SandboxServiceRunStore(store_dir))
    collector.refresh()
    registry = CollectorRegistry()
    registry.register(collector)
    return {
        sample.labels["status"]: sample.value
        for family in text_string_to_metric_families(generate_latest(registry).decode())
        for sample in family.samples
        if sample.name == "amp_microbox_runs_total" and sample.value
    }


def test_the_exporter_counts_stored_runs_under_agent_microbox_statuses(
    tmp_path: Path, agents_file: Path, backend: FakeBackend, workspace: tuple[str, str]
) -> None:
    # The exporter knows agent-microbox's v1 run statuses by name; a status it does not
    # know would land under "(other)".
    store_dir = tmp_path / "store"
    app = create_app(
        agents_file=agents_file, backend=backend, store=FilesystemObjectStore(store_dir)
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for task in ("true", "exit 3"):
            wait_for(
                client, client.post("/v1/runs", json=run_body(workspace, task)).json()["run_id"]
            )

    assert exported_runs_by_status(store_dir) == {"succeeded": 1, "agent_failed": 1}


@pytest.mark.parametrize("end", ["stop", "kill"])
def test_the_exporter_counts_a_run_ended_during_its_checks_as_the_service_shows_it(
    tmp_path: Path, agents_file: Path, backend: FakeBackend, end: str
) -> None:
    # What the agent left says `succeeded`, and is stored before the checks run.
    repository = tmp_path / "repository"
    commit = configured_repository(repository, '[checks]\nslow = "sleep 60"\n')
    body = run_body((repository.as_uri(), commit), "echo done > done.txt")
    store_dir = tmp_path / "store"
    app = create_app(
        agents_file=agents_file, backend=backend, store=FilesystemObjectStore(store_dir)
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run_id = client.post("/v1/runs", json=body).json()["run_id"]
        path = f"/v1/runs/{run_id}"
        deadline = time.monotonic() + 20
        while client.get(path).json()["outputs"]["patch"] is None or not backend.live():
            assert time.monotonic() < deadline, "the checks never began"
            time.sleep(0.02)
        meanwhile = exported_runs_by_status(store_dir)
        client.post(f"{path}/stop" if end == "stop" else "/v1/kill")
        run = wait_for(client, run_id)

        assert exported_runs_by_status(store_dir) == {run["status"]: 1}
    assert run["status"] == {"stop": "stopped", "kill": "killed"}[end]
    # Counted once it has ended: a counter never takes back what it said.
    assert meanwhile == {}


def test_a_stop_while_the_end_is_written_down_is_in_what_is_written(
    agents_file: Path, backend: FakeBackend, workspace: tuple[str, str]
) -> None:
    answers: list[int] = []

    class StopsAtTheLastMoment(InMemoryObjectStore):
        def put(self, key: str, data: bytes) -> None:
            super().put(key, data)
            if key.endswith("/run.json") and json.loads(data)["status"] == "succeeded":
                answers.append(client.post(f"/v1/{key.removesuffix('/run.json')}/stop").status_code)

    store = StopsAtTheLastMoment()
    app = create_app(agents_file=agents_file, backend=backend, store=store)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run = wait_for(client, client.post("/v1/runs", json=run_body(workspace)).json()["run_id"])

    assert answers == [202]
    assert run["status"] == json.loads(stored(store, run, "metadata"))["status"] == "stopped"


class PiiCountingBackend(FakeBackend):
    """The fake backend, with the PII counts a backend on the PII service's path reports."""

    def __init__(self, pii: PiiCounts | None) -> None:
        super().__init__(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
        self.pii = pii

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        return dataclasses.replace(super().collect(sandbox), pii=self.pii)


def test_a_runs_pii_counts_are_stored_in_its_metadata_and_become_its_detection_rate(
    tmp_path: Path, agents_file: Path, workspace: tuple[str, str]
) -> None:
    store_dir = tmp_path / "store"
    backend = PiiCountingBackend(PiiCounts(model_requests=2, detections=10))
    store = FilesystemObjectStore(store_dir)
    body = {**run_body(workspace), "scenario": "pii-round-trip"}
    # Fixed ids: the exporter orders runs by id, and two made in one second sort at random.
    ids = iter(f"20261220T100000Z-{n:016x}" for n in range(1, 3))
    app = create_app(
        agents_file=agents_file, backend=backend, store=store, run_id=lambda: next(ids)
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        first = wait_for(client, client.post("/v1/runs", json=body).json()["run_id"])
        backend.pii = None
        second = wait_for(client, client.post("/v1/runs", json=body).json()["run_id"])

    metadata = json.loads(store.get(cast(dict[str, str], first["outputs"])["metadata"]))
    # Counts only: the run's metadata names no value and no entity type.
    assert metadata["pii"] == {"model_requests": 2, "detections": 10}
    assert "pii" not in json.loads(store.get(cast(dict[str, str], second["outputs"])["metadata"]))
    collector = RunHistoryCollector(SandboxServiceRunStore(store_dir))
    collector.refresh()
    registry = CollectorRegistry()
    registry.register(collector)
    baseline = {
        sample.labels["signal"]: sample.value
        for family in text_string_to_metric_families(generate_latest(registry).decode())
        for sample in family.samples
        if sample.name == "amp_drift_baseline_mean"
    }
    assert baseline["pii_detection_rate"] == 5.0


MICROVM_CONFIG = """
namespace = "amp-runs"
runner_image = "localhost/amp/microvm-runner:src-test"
forwarder_image = "localhost/amp/forwarder:src-test"
runner_uid = RUNNER_UID
policy_canary = "10.0.0.4:6443"

[images.scripted]
microbox_image = "microbox-base"
agent_uid = 1000
"""


def test_the_service_does_not_start_when_microbox_would_run_as_the_agent_uid(
    tmp_path: Path, agents_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The deployment fails: the sandbox service's pod never serves, helmfile's wait fails."""
    config = tmp_path / "microvm.toml"
    config.write_text(MICROVM_CONFIG.replace("RUNNER_UID", "1000"))

    with pytest.raises(SystemExit) as stopped:
        server_main(
            [
                "--agents",
                str(agents_file),
                "--store-dir",
                str(tmp_path / "runs"),
                "--backend",
                "microvm",
                "--microvm-config",
                str(config),
                "--handover-dir",
                str(tmp_path),
            ]
        )

    assert stopped.value.code == 2
    assert "guest agent UID" in capsys.readouterr().err


@pytest.mark.parametrize("limit", ["0", "3601", "nan"])
def test_the_platforms_own_time_limit_is_within_the_same_bounds(
    tmp_path: Path, agents_file: Path, capsys: pytest.CaptureFixture[str], limit: str
) -> None:
    arguments = ["--agents", str(agents_file), "--store-dir", str(tmp_path / "runs")]

    with pytest.raises(SystemExit) as stopped:
        server_main([*arguments, "--wall-clock-limit", limit])

    assert stopped.value.code == 2
    assert "--wall-clock-limit must be from 1 to 3600 seconds" in capsys.readouterr().err


@pytest.fixture
def start_service(
    agents_file: Path, handover: Path, tmp_path: Path
) -> Iterator[Callable[[], tuple[subprocess.Popen[bytes], int]]]:
    """Starts the service's command as a process of its own, each time with the same
    directories; answers it and the port it will serve."""
    with contextlib.ExitStack() as stop:

        def start() -> tuple[subprocess.Popen[bytes], int]:
            with socket.create_server(("127.0.0.1", 0)) as free:
                port = int(free.getsockname()[1])
            command = [
                *(sys.executable, "-c", "from amp_sandbox_service.server import main; main()"),
                *("--agents", str(agents_file), "--store-dir", str(tmp_path / "runs")),
                *("--handover-dir", str(handover), "--port", str(port)),
            ]
            process = subprocess.Popen(command)  # noqa: S603 - the service's own command
            stop.callback(process.wait)
            stop.callback(process.kill)
            return process, port

        yield start


def serves(port: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port)):
            return True
        time.sleep(0.05)
    return False


def test_a_second_service_waits_until_the_first_has_ended(
    start_service: Callable[[], tuple[subprocess.Popen[bytes], int]], handover: Path
) -> None:
    """An update starts the new pod while the old one still ends. A service that starts
    destroys the runs and repositories it finds, so it must not start beside another."""
    first, first_port = start_service()
    assert serves(first_port, within=30)
    (handover / "repo-of-the-first").mkdir()

    _, second_port = start_service()
    assert not serves(second_port, within=4)
    assert (handover / "repo-of-the-first").exists()

    first.kill()  # however it ends

    assert serves(second_port, within=30)
    assert not (handover / "repo-of-the-first").exists()


def test_a_service_that_waits_for_another_ends_when_it_is_told_to(
    start_service: Callable[[], tuple[subprocess.Popen[bytes], int]], handover: Path
) -> None:
    """In its container it is process 1, which SIGTERM ends only through a handler: exit code
    0 here, not the signal's."""
    _, first_port = start_service()
    assert serves(first_port, within=30)
    (handover / "repo-of-the-first").mkdir()
    second, second_port = start_service()
    assert not serves(second_port, within=4)

    second.terminate()

    assert second.wait(timeout=5) == 0
    assert (handover / "repo-of-the-first").exists()


def test_a_caller_that_stalls_does_not_keep_the_service_from_ending(
    start_service: Callable[[], tuple[subprocess.Popen[bytes], int]], handover: Path
) -> None:
    """Kubernetes kills it after 30 seconds, and then it would clean up nothing."""
    service, port = start_service()
    assert serves(port, within=30)
    base = f"http://127.0.0.1:{port}/v1/repositories"
    announced = httpx2.post(base, json={"size_bytes": 10}).json()["repository_id"]

    with socket.create_connection(("127.0.0.1", port)) as caller:
        caller.sendall(
            f"PUT /v1/repositories/{announced} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Content-Length: 10\r\n\r\nx".encode()
        )
        deadline = time.monotonic() + 10
        while not list(handover.iterdir()):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        service.terminate()
        service.wait(timeout=20)

    assert not list(handover.iterdir())


@pytest.fixture
def upstream_dir(tmp_path: Path) -> Path:
    """The key proxy chart's ConfigMap, mounted; the kubelet replaces its files when the
    upstream is switched, without a restart of this service."""
    directory = tmp_path / "upstream"
    directory.mkdir()
    return directory


@pytest.mark.parametrize("name", ["mock", "ollama", "anthropic"])
def test_the_service_names_the_active_model_upstream(
    agents_file: Path,
    backend: FakeBackend,
    store: InMemoryObjectStore,
    upstream_dir: Path,
    name: str,
) -> None:
    (upstream_dir / "name").write_text("mock\n")
    app = create_app(
        agents_file=agents_file, backend=backend, store=store, upstream_dir=upstream_dir
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        (upstream_dir / "name").write_text(f"{name}\n")
        assert client.get("/v1/upstream").json() == {"name": name, "leaving": None}


def test_the_service_says_which_upstream_a_switch_has_not_left_yet(
    agents_file: Path, backend: FakeBackend, store: InMemoryObjectStore, upstream_dir: Path
) -> None:
    (upstream_dir / "name").write_text("mock")
    (upstream_dir / "leaving").write_text("anthropic")
    app = create_app(
        agents_file=agents_file, backend=backend, store=store, upstream_dir=upstream_dir
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/v1/upstream").json() == {"name": "mock", "leaving": "anthropic"}


def test_an_upstream_the_service_cannot_tell_is_null_not_a_guess(
    agents_file: Path, backend: FakeBackend, store: InMemoryObjectStore, upstream_dir: Path
) -> None:
    for directory in (upstream_dir, None):
        app = create_app(
            agents_file=agents_file, backend=backend, store=store, upstream_dir=directory
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            assert client.get("/v1/upstream").json() == {"name": None, "leaving": None}
