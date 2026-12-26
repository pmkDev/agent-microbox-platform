"""The repository's checks in a run, at the service's HTTP interface with the fake backend (T1)."""

import json
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest
from amp_sandbox.backend import (
    PackagesId,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.fake import FakeBackend
from amp_sandbox.testing.contract import commit_all
from amp_sandbox.workspace import bundle_start_commit
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

StartRun = Callable[..., str]


@pytest.fixture
def start_run(client: TestClient, workspace: tuple[str, str], tmp_path: Path) -> StartRun:
    """Start a run on a repository with ``checks``, handed over as ``amp run`` does it."""

    def start(checks: str, task: str) -> str:
        repository = Path(workspace[0].removeprefix("file://"))
        (repository / ".amp.toml").write_text(f"[checks]\n{checks}\n")
        commit = commit_all(repository, "with checks")
        bundle = tmp_path / "start.bundle"
        bundle_start_commit(repository / ".git" / "objects", commit, bundle)
        content = bundle.read_bytes()
        announced = client.post("/v1/repositories", json={"size_bytes": len(content)}).json()
        repository_id = str(announced["repository_id"])
        assert client.put(f"/v1/repositories/{repository_id}", content=content).status_code == 200
        body = {
            "agent": "claude-code",
            "repository_id": repository_id,
            "base_commit": commit,
            "task": task,
        }
        return str(client.post("/v1/runs", json=body).json()["run_id"])

    return start


def ended(client: TestClient, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + 30
    while (run := client.get(f"/v1/runs/{run_id}").json())["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return run


def results(run: dict[str, object]) -> dict[object, object]:
    return {
        check["name"]: check["result"] for check in cast(list[dict[str, object]], run["checks"])
    }


def test_a_run_reports_its_checks_apart_from_its_status(
    client: TestClient, start_run: StartRun, handover: Path
) -> None:
    run_id = start_run(
        'tests = "grep -q changed README.md && echo all well"\nlint = "echo a mistake; exit 3"',
        "echo changed > README.md",
    )
    run = ended(client, run_id)

    # The agent did its work; that the patch does not pass is said elsewhere.
    assert (run["status"], run["exit_code"], run["error"]) == ("succeeded", 0, None)
    tests, lint = cast(list[dict[str, object]], run["checks"])
    assert isinstance(tests.pop("duration_ms"), int)
    assert tests == {
        "name": "tests",
        "command": "grep -q changed README.md && echo all well",
        "result": "passed",
        "exit_code": 0,
        "error": None,
    }
    assert (lint["name"], lint["result"], lint["exit_code"]) == ("lint", "failed", 3)
    lines = client.get(f"/v1/runs/{run_id}/outputs/checks").text.splitlines()
    entries = [json.loads(line) for line in lines]
    assert [entry["output"] for entry in entries] == ["all well\n", "a mistake\n"]
    assert [entry["omitted_bytes"] for entry in entries] == [0, 0]
    assert {(entry["schema_version"], entry["run_id"]) for entry in entries} == {(1, run_id)}
    # A failed check costs nobody the patch.
    assert "+changed" in client.get(f"/v1/runs/{run_id}/outputs/patch").text
    assert not list(handover.iterdir())


def test_the_run_goes_on_until_its_checks_have_ended(
    client: TestClient, start_run: StartRun, backend: FakeBackend
) -> None:
    run_id = start_run('slow = "sleep 60"', "echo changed > README.md")
    deadline = time.monotonic() + 20
    while client.get(f"/v1/runs/{run_id}").json()["outputs"]["patch"] is None or not backend.live():
        assert time.monotonic() < deadline
        time.sleep(0.02)

    assert client.get(f"/v1/runs/{run_id}").json()["status"] == "running"
    client.post("/v1/kill")
    killed = ended(client, run_id)

    assert killed["status"] == "killed"
    assert "passed" not in results(killed).values()
    assert backend.live() == frozenset()
    assert client.get(f"/v1/runs/{run_id}/outputs/patch").status_code == 200


def test_a_run_can_be_stopped_while_its_checks_run(
    client: TestClient, start_run: StartRun, backend: FakeBackend, handover: Path
) -> None:
    run_id = start_run('quick = "true"\nslow = "sleep 60"', "echo changed > README.md")
    deadline = time.monotonic() + 20
    while client.get(f"/v1/runs/{run_id}").json()["outputs"]["patch"] is None or not backend.live():
        assert time.monotonic() < deadline
        time.sleep(0.02)

    assert client.post(f"/v1/runs/{run_id}/stop").status_code == 202
    run = ended(client, run_id)

    assert (run["status"], run["error"]) == ("stopped", "stopped by request")
    assert backend.live() == frozenset()
    assert not list(handover.iterdir())
    # The agent had done its work.
    assert "+changed" in client.get(f"/v1/runs/{run_id}/outputs/patch").text
    assert "passed" not in results(run).values()


@pytest.mark.parametrize(
    ("task", "status"),
    [("true", "succeeded"), ("echo changed > README.md; exit 3", "agent_failed")],
)
def test_without_a_patch_there_is_nothing_to_check(
    client: TestClient, start_run: StartRun, task: str, status: str
) -> None:
    run = ended(client, start_run('tests = "true"', task))

    assert (run["status"], run["checks"]) == (status, [])
    assert cast(dict[str, object], run["outputs"])["checks"] is None


class NoSecondBox(FakeBackend):
    """A backend that has no room for a check box."""

    def start(self, request: RunRequest) -> SandboxId:
        if request.patch is not None:
            raise OSError("no space left")
        return super().start(request)


class TestWithoutACheckBox:
    @pytest.fixture
    def client(self, agents_file: Path, handover: Path) -> Iterator[TestClient]:
        backend = NoSecondBox(
            model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30
        )
        store = InMemoryObjectStore()
        app = create_app(agents_file=agents_file, backend=backend, store=store, handover=handover)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            yield client

    def test_a_check_box_that_cannot_start_costs_neither_the_patch_nor_a_final_status(
        self, client: TestClient, start_run: StartRun
    ) -> None:
        run = ended(client, start_run('tests = "true"', "echo changed > README.md"))

        assert run["status"] == "succeeded"
        assert results(run) == {"tests": "error"}
        [check] = cast(list[dict[str, object]], run["checks"])
        assert "no space left" in str(check["error"])
        assert client.get(f"/v1/runs/{run['run_id']}/outputs/patch").status_code == 200


# --- packages (ADR-0020) --------------------------------------------------------------------


class Fetching(FakeBackend):
    """Counts what is fetched, and waits in the fetch as long as a test wants."""

    def __init__(self, *, refuse: bool = False, wait: bool = False) -> None:
        super().__init__(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
        self.refuse = refuse
        self.wait = wait
        self.seen: list[tuple[str, PackagesId | None]] = []
        self.fetching = threading.Event()

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        self.fetching.set()
        if self.wait:
            assert request.stopped.wait(20)
            raise SandboxGoneError("stopped")
        if self.refuse:
            raise RunRefusedError(RunStatus.PACKAGES_REJECTED, "ms 2.1.3 has another hash")
        self.seen.append(("fetched", None))
        return PackagesId("pkg-1")

    def start(self, request: RunRequest) -> SandboxId:
        self.seen.append(("agent" if request.patch is None else "checks", request.packages))
        return super().start(request)

    def remove_packages(self, packages: PackagesId) -> None:
        self.seen.append(("removed", packages))


@pytest.mark.parametrize("backend", [Fetching()])
def test_both_boxes_of_a_run_get_the_packages_that_were_fetched_once(
    client: TestClient, backend: Fetching, start_run: StartRun
) -> None:
    run = ended(client, start_run('test = "true"', "echo changed > README.md"))

    assert run["status"] == "succeeded", run
    assert backend.seen == [
        ("fetched", None),
        ("agent", "pkg-1"),
        ("checks", "pkg-1"),
        ("removed", "pkg-1"),
    ]


class FullDisk(FakeBackend):
    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        raise OSError("no space left")


@pytest.mark.parametrize(
    "backend",
    [FullDisk(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)],
)
def test_a_fetch_without_room_is_not_reported_as_a_fault_of_the_run_log(
    client: TestClient, start_run: StartRun
) -> None:
    run = ended(client, start_run('test = "true"', "true"))

    assert run["status"] == "internal_error"
    assert run["error"] == "cannot fetch the packages: no space left"


@pytest.mark.parametrize("backend", [Fetching(refuse=True)])
def test_a_refused_package_ends_the_run_before_any_box(
    client: TestClient, backend: Fetching, start_run: StartRun
) -> None:
    run = ended(client, start_run('test = "true"', "true"))

    assert (run["status"], run["exit_code"]) == ("packages_rejected", 12)
    assert run["error"] == "ms 2.1.3 has another hash"
    assert backend.seen == []


@pytest.mark.parametrize("backend", [Fetching(wait=True)])
def test_a_stop_ends_a_run_that_is_fetching(
    client: TestClient, backend: Fetching, store: InMemoryObjectStore, start_run: StartRun
) -> None:
    run_id = start_run('test = "true"', "true")
    assert backend.fetching.wait(20)

    assert client.post(f"/v1/runs/{run_id}/stop").status_code == 202

    run = ended(client, run_id)
    assert (run["status"], run["error"]) == ("stopped", "stopped by request")
    assert backend.seen == []
    # What the exporter counts it by.
    assert json.loads(store.get(f"runs/{run_id}/run.json"))["status"] == "stopped"


class StoppedAfterItsFetch(Fetching):
    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        fetched = super().fetch_packages(request)
        request.stopped.set()
        return fetched


@pytest.mark.parametrize("backend", [StoppedAfterItsFetch()])
def test_a_run_that_is_stopped_after_its_fetch_leaves_no_packages(
    client: TestClient, backend: Fetching, start_run: StartRun
) -> None:
    run = ended(client, start_run('test = "true"', "true"))

    assert (run["status"], run["error"]) == ("stopped", "stopped by request")
    assert backend.seen == [("fetched", None), ("removed", "pkg-1")]


class Unexpected(FakeBackend):
    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        raise RuntimeError("nobody expected this")


@pytest.mark.parametrize(
    "backend",
    [Unexpected(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)],
)
def test_a_fetch_that_fails_in_a_way_nobody_expected_says_so(
    client: TestClient, start_run: StartRun
) -> None:
    run = ended(client, start_run('test = "true"', "true"))

    assert run["status"] == "internal_error"
    assert run["error"] == "unexpected error: RuntimeError('nobody expected this')"


@pytest.mark.parametrize("backend", [Fetching(wait=True)])
def test_a_kill_ends_a_run_that_is_fetching(
    client: TestClient, backend: Fetching, start_run: StartRun
) -> None:
    run_id = start_run('test = "true"', "true")
    assert backend.fetching.wait(20)

    client.post("/v1/kill")

    assert ended(client, run_id)["status"] == "killed"
    assert backend.seen == []
