"""Every run records what it ran with, read through the run interface.

The box is the fake backend's, with the records a microbox run has in its events: the binary's
version, the image it verified and the toolchain bundles it verified and copied.
"""

import dataclasses
import json
import os
import shutil
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from amp_sandbox.backend import RunOutputs, RunRefusedError, RunRequest, RunStatus, SandboxId
from amp_sandbox.fake import FakeBackend
from amp_sandbox.repository_config import Toolchain
from amp_sandbox_service.app import create_app
from amp_sandbox_service.run_log import Entry, ModelTraffic, Page, SourceError
from amp_sandbox_service.storage import InMemoryObjectStore
from amp_sandbox_service.upstream import read_upstream
from starlette.testclient import TestClient

from .conftest import AGENTS_TOML, git

COMMIT = "1" * 40
IMAGE = "ghcr.io/pmkdev/microbox-claude@sha256:" + "a" * 64
BUNDLE = "ghcr.io/pmkdev/microbox-toolchain-python@sha256:" + "b" * 64


@dataclasses.dataclass(frozen=True)
class Box:
    """What the box of a run reports."""

    version: str = "0.2.0"
    image: str = IMAGE
    bundle: str = BUNDLE
    copied: bool = True


class Microbox(FakeBackend):
    """The fake backend, which reports as microbox does."""

    def __init__(self, box: Box, **options: Any) -> None:
        super().__init__(
            model_credential="dummy-secret-0000",
            wall_clock_limit_s=options.pop("wall_clock_limit_s", 30),
            toolchains={Toolchain("python", "3.13.1"): Path("/usr/bin")},
            **options,
        )
        self.box = box

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        outputs = super().collect(sandbox)
        records = [json.loads(line) for line in outputs.events.splitlines()]
        [started] = [r for r in records if r["type"] == "run_started"]
        started["cli_version"] = self.box.version
        records.append({"type": "image_verified", "image": self.box.image})
        for toolchain in started["policy"].get("toolchains", []):
            name = f"{toolchain['name']}@{toolchain['version']}"
            records.append(
                {"type": "toolchain_verified", "toolchain": name, "bundle": self.box.bundle}
            )
            if self.box.copied:
                records.append({"type": "toolchain_copied", "toolchain": name})
        events = b"".join(json.dumps(r).encode() + b"\n" for r in records)
        return dataclasses.replace(outputs, events=events)


class Traffic:
    """A model path on which these models answered every run."""

    def __init__(self, *models: str, gap: bool = False) -> None:
        self.entries: list[Entry] = [
            {"ts": "2026-12-25T00:00:00Z", "type": "model_message", "text": "hi", "model": m}
            for m in models
        ]
        if gap:
            self.entries.append(
                {"ts": "2026-12-25T00:00:00Z", "type": "gap", "source": "model_traffic"}
            )

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        return Page("s", after, self.entries[after:], 0, "ended")

    def forget(self, run_id: str) -> None:
        pass


class Unreachable:
    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        raise SourceError("no answer")

    def forget(self, run_id: str) -> None:
        pass


def mount(directory: Path, **files: str) -> Path:
    """The key proxy's ConfigMap with these keys, mounted as the kubelet does it: a change
    replaces every file at once, by one link to a new folder."""
    generation = directory / f"..{time.monotonic_ns()}"
    generation.mkdir(parents=True)
    for key, value in files.items():
        (generation / key).write_text(value)
    data, new = directory / "..data", directory / "..data_tmp"
    old = data.resolve() if data.is_symlink() else None
    new.symlink_to(generation.name)
    new.rename(data)
    for key in files:
        if not (directory / key).is_symlink():
            (directory / key).symlink_to(f"..data/{key}")
    for link in directory.iterdir():
        if link.is_symlink() and link.name != "..data" and link.name not in files:
            link.unlink()
    if old is not None:
        shutil.rmtree(old)
    return directory


@pytest.fixture
def repository(tmp_path: Path) -> tuple[str, str]:
    """A repository whose config names a toolchain."""
    repo = tmp_path / "with-toolchain"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / ".amp.toml").write_text('[toolchains]\npython = "3.13.1"\n')
    git(repo, "add", "--all")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    return repo.as_uri(), git(repo, "rev-parse", "HEAD")


@pytest.fixture
def run_body(repository: tuple[str, str]) -> dict[str, object]:
    return {
        "agent": "claude-code",
        "workspace_repository": repository[0],
        "base_commit": repository[1],
        "task": "true",
    }


@contextmanager
def service(
    tmp_path: Path,
    *,
    box: Box = Box(),
    models: ModelTraffic | None = None,
    agents: str = AGENTS_TOML,
    amp_commit: str = COMMIT,
    store: InMemoryObjectStore | None = None,
    backend: FakeBackend | None = None,
    upstream: str | None = "mock",
) -> Generator[TestClient]:
    agents_file = tmp_path / "agents.toml"
    agents_file.write_text(agents)
    app = create_app(
        agents_file=agents_file,
        backend=backend or Microbox(box),
        store=store or InMemoryObjectStore(),
        run_log=models if models is not None else Traffic("claude-haiku-5-5"),
        amp_commit=amp_commit,
        upstream_dir=None if upstream is None else mount(tmp_path / "upstream", name=upstream),
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def started(client: TestClient, body: dict[str, object]) -> str:
    answer = client.post("/v1/runs", json=body)
    assert answer.status_code == 202, answer.text
    return str(answer.json()["run_id"])


def ended(client: TestClient, run_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while (run := client.get(f"/v1/runs/{run_id}").json())["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return run


def record(client: TestClient, run_id: str) -> dict[str, Any]:
    answer = client.get(f"/v1/runs/{run_id}/outputs/factory_state")
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == "application/json"
    return answer.json()


def state_of(tmp_path: Path, body: dict[str, object], **options: Any) -> dict[str, Any]:
    with service(tmp_path, **options) as client:
        run_id = started(client, body)
        ended(client, run_id)
        found = record(client, run_id)
    assert (found["schema_version"], found["run_id"]) == (1, run_id)
    return found["state"]


def test_a_run_records_what_its_box_and_its_model_traffic_reported(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    assert state_of(tmp_path, run_body) == {
        "amp_commit": {"value": COMMIT},
        "microbox_version": {"value": "0.2.0"},
        "agent_image": {"value": IMAGE},
        "toolchains": {"value": [{"name": "python", "version": "3.13.1", "bundle": BUNDLE}]},
        "models": {"value": ["claude-haiku-5-5"]},
        "model_upstream": {"value": "mock"},
        "agent_definition": {
            "value": {
                "name": "claude-code",
                "image": "microbox-claude",
                "profiles": ["amp-host-service"],
                "secret_source": "key-proxy",
                "model": None,
            }
        },
        "skills": {"value": None, "unknown": _SKILLS},
        "start_commit": {"value": run_body["base_commit"]},
    }


_SKILLS = (
    "AMP gives an agent no skills of its own and does not see which ones it loads: a"
    " repository's are part of the start commit, an image's of the agent image"
)


def test_two_runs_with_the_same_setup_have_the_same_state(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    with service(tmp_path) as client:
        first, second = started(client, run_body), started(client, run_body)
        ended(client, first)
        ended(client, second)
        one, other = record(client, first), record(client, second)

    assert one["run_id"] != other["run_id"]
    assert {**one, "run_id": None} == {**other, "run_id": None}


@pytest.mark.parametrize(
    ("part", "change"),
    [
        ("microbox_version", {"box": Box(version="0.3.0")}),
        ("agent_image", {"box": Box(image=IMAGE.replace("a" * 64, "c" * 64))}),
        ("toolchains", {"box": Box(bundle=BUNDLE.replace("b" * 64, "d" * 64))}),
        ("models", {"models": Traffic("claude-sonnet-5-6")}),
        # The mock model answers with the name it is asked for, so only this tells it apart.
        ("model_upstream", {"upstream": "anthropic"}),
        ("agent_definition", {"agents": AGENTS_TOML.replace("amp-host-service", "offline")}),
        ("amp_commit", {"amp_commit": "2" * 40}),
    ],
)
def test_changing_one_part_changes_exactly_that_part(
    tmp_path: Path, run_body: dict[str, object], part: str, change: dict[str, Any]
) -> None:
    before = state_of(tmp_path, run_body)
    after = state_of(tmp_path, run_body, **change)

    assert [name for name in before if before[name] != after[name]] == [part]


def test_another_start_commit_changes_only_the_start_commit(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    before = state_of(tmp_path, run_body)
    repo = Path(str(run_body["workspace_repository"]).removeprefix("file://"))
    commit = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "next")
    git(repo, *commit, "--allow-empty")
    after = state_of(tmp_path, {**run_body, "base_commit": git(repo, "rev-parse", "HEAD")})

    assert [name for name in before if before[name] != after[name]] == ["start_commit"]


def test_what_nothing_observed_is_unknown_with_a_reason(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    """The fake backend reports no microbox, no image and no bundle, and here no model path
    records the run: the configured image and toolchain are not passed off as used."""
    backend = FakeBackend(
        model_credential="dummy-secret-0000",
        wall_clock_limit_s=30,
        toolchains={Toolchain("python", "3.13.1"): Path("/usr/bin")},
    )
    state = state_of(
        tmp_path, run_body, backend=backend, models=Unreachable(), amp_commit="", upstream=None
    )

    unobserved = ("amp_commit", "microbox_version", "agent_image", "toolchains", "models")
    for name in (*unobserved, "model_upstream"):
        assert state[name]["value"] is None, name
        assert state[name]["unknown"], name
    assert state["start_commit"] == {"value": run_body["base_commit"]}


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        (Traffic("m-2", "m-1", "m-2"), ["m-1", "m-2"]),
        # No model call: none answered.
        (Traffic(), []),
        (Traffic("m-1", gap=True), None),
    ],
)
def test_the_models_are_those_that_answered(
    tmp_path: Path, run_body: dict[str, object], models: Traffic, expected: list[str] | None
) -> None:
    assert state_of(tmp_path, run_body, models=models)["models"]["value"] == expected


def test_a_bundle_that_was_not_copied_into_the_box_is_not_passed_off_as_used(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    state = state_of(tmp_path, run_body, box=Box(copied=False))

    assert state["toolchains"]["value"] is None
    assert state["toolchains"]["unknown"]


class FullStore(InMemoryObjectStore):
    """Takes no more of a run's log."""

    def append(self, key: str, data: bytes) -> None:
        raise OSError("no space left on device")


def test_the_models_are_unknown_when_the_log_could_not_be_stored(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    state = state_of(tmp_path, run_body, store=FullStore())

    assert state["models"]["value"] is None
    assert state["models"]["unknown"]


def test_a_checkout_with_changes_is_not_passed_off_as_its_commit(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    state = state_of(tmp_path, run_body, amp_commit=f"{COMMIT}+changes")

    assert state["amp_commit"]["value"] is None
    assert COMMIT in state["amp_commit"]["unknown"]


@pytest.mark.parametrize(
    ("task", "status"),
    [("exit 3", "agent_failed"), ("sleep 30", "limit_reached")],
)
def test_a_run_that_did_not_succeed_has_the_record_too(
    tmp_path: Path, run_body: dict[str, object], task: str, status: str
) -> None:
    backend = Microbox(Box(), wall_clock_limit_s=0.5)
    with service(tmp_path, backend=backend) as client:
        run_id = started(client, {**run_body, "task": task})
        assert ended(client, run_id)["status"] == status
        state = record(client, run_id)["state"]

    assert state["agent_image"] == {"value": IMAGE}
    assert state["microbox_version"] == {"value": "0.2.0"}


def test_a_run_refused_before_its_box_has_the_record_too(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    backend = FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30)
    with service(tmp_path, backend=backend) as client:
        run_id = started(client, run_body)
        assert ended(client, run_id)["status"] == "toolchain_rejected"
        state = record(client, run_id)["state"]

    for name in ("start_commit", "microbox_version", "agent_image", "toolchains"):
        assert state[name]["unknown"] == "the run ended before a box was started", name
    assert state["amp_commit"] == {"value": COMMIT}


class LacksAPackage(Microbox):
    """Its agent needs a package that the lockfiles do not name, so the run ends in its box."""

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        outputs = super().collect(sandbox)
        ended = dataclasses.replace(
            outputs.summary, status=RunStatus.PACKAGES_REJECTED, error="left-pad is not locked"
        )
        return dataclasses.replace(outputs, summary=ended, patch=b"")


def test_a_run_that_ends_for_a_package_in_its_box_has_what_the_box_reported(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    with service(tmp_path, backend=LacksAPackage(Box())) as client:
        run_id = started(client, run_body)
        assert ended(client, run_id)["status"] == "packages_rejected"
        state = record(client, run_id)["state"]

    assert state["agent_image"] == {"value": IMAGE}
    assert state["start_commit"] == {"value": run_body["base_commit"]}
    assert state["toolchains"]["value"][0]["bundle"] == BUNDLE


class Refuses(Microbox):
    """Refuses a run's packages before there is a box."""

    def start(self, request: RunRequest) -> SandboxId:
        raise RunRefusedError(RunStatus.PACKAGES_REJECTED, "ms 2.1.3 has another hash")


def test_a_run_whose_packages_are_refused_says_that_it_had_no_box(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    with service(tmp_path, backend=Refuses(Box())) as client:
        run_id = started(client, run_body)
        assert ended(client, run_id)["status"] == "packages_rejected"
        state = record(client, run_id)["state"]

    for name in ("start_commit", "microbox_version", "agent_image", "toolchains"):
        assert state[name]["unknown"] == "the run ended before a box was started", name


class MicroboxRefuses(Microbox):
    """agent-microbox itself refuses the packages: after its image check, before the box."""

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        outputs = super().collect(sandbox)
        reason = "the packages folder has a link"
        events = [json.loads(line) for line in outputs.events.splitlines()]
        kept = [e for e in events if e["type"] in ("run_started", "image_verified")]
        kept.append({**kept[-1], "type": "packages_rejected", "reason": reason})
        ended = dataclasses.replace(
            outputs.summary, status=RunStatus.PACKAGES_REJECTED, error=reason
        )
        return dataclasses.replace(
            outputs,
            summary=ended,
            patch=b"",
            events="".join(json.dumps(e) + "\n" for e in kept).encode(),
        )


def test_a_run_whose_packages_agent_microbox_refuses_had_no_box_either(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    with service(tmp_path, backend=MicroboxRefuses(Box())) as client:
        run_id = started(client, run_body)
        assert ended(client, run_id)["status"] == "packages_rejected"
        state = record(client, run_id)["state"]

    for name in ("start_commit", "agent_image", "toolchains"):
        assert state[name]["unknown"] == "the run ended before a box was started", name


class Held(Microbox):
    """Starts no box before it is let go."""

    def __init__(self) -> None:
        super().__init__(Box())
        self.go = threading.Event()
        self.reached = threading.Event()

    def start(self, request: RunRequest) -> SandboxId:
        self.reached.set()
        assert self.go.wait(30)
        return super().start(request)


def _to_claude(at: Path) -> None:
    mount(at, name="anthropic")


def _begins_to_leave_claude(at: Path) -> None:
    mount(at, name="anthropic", leaving="anthropic")


def _completes_the_way_back(at: Path) -> None:
    mount(at, name="mock")


def _there_and_back(at: Path) -> None:
    mount(at, name="anthropic")
    mount(at, name="anthropic", leaving="anthropic")
    mount(at, name="mock", leaving="anthropic")
    mount(at, name="mock")


def _nothing(at: Path) -> None:
    pass


@pytest.mark.parametrize(
    ("before", "during", "expected"),
    [
        ({"name": "anthropic"}, _nothing, "anthropic"),
        ({"name": "mock"}, _to_claude, None),
        ({"name": "mock"}, _there_and_back, None),
        ({"name": "anthropic"}, _begins_to_leave_claude, None),
        ({"name": "mock", "leaving": "anthropic"}, _nothing, None),
        ({"name": "mock", "leaving": "anthropic"}, _completes_the_way_back, None),
        ({}, _nothing, None),
        ({}, _to_claude, None),
    ],
)
def test_the_model_upstream_is_known_only_if_it_was_one_for_the_whole_run(
    tmp_path: Path,
    run_body: dict[str, object],
    before: dict[str, str],
    during: Callable[[Path], None],
    expected: str | None,
) -> None:
    backend, at = Held(), tmp_path / "upstream"
    with service(tmp_path, backend=backend) as client:
        mount(at, **before)
        run_id = started(client, run_body)
        assert backend.reached.wait(30)
        during(at)
        backend.go.set()
        ended(client, run_id)
        upstream = record(client, run_id)["state"]["model_upstream"]

    assert upstream["value"] == expected
    assert (expected is None) == bool(upstream.get("unknown"))


def test_a_switch_that_goes_on_while_the_files_are_read_is_noticed(tmp_path: Path) -> None:
    """``name`` is a pipe, so that the switch gets this far exactly while it is read."""
    os.mkfifo(tmp_path / "name")

    def switch() -> None:
        with (tmp_path / "name").open("w") as name:  # waits for the reader
            (tmp_path / "leaving").write_text("anthropic")
            name.write("mock")

    switching = threading.Thread(target=switch, daemon=True)
    switching.start()
    found = read_upstream(tmp_path)
    switching.join(10)

    assert (found.name, found.leaving) == ("mock", "anthropic")


def with_a_check(body: dict[str, object], command: str) -> dict[str, object]:
    """``body`` on a start commit whose repository config names this check."""
    repo = Path(str(body["workspace_repository"]).removeprefix("file://"))
    with (repo / ".amp.toml").open("a") as config:
        config.write(f"[checks]\nslow = {json.dumps(command)}\n")
    author = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    git(repo, *author, "commit", "--all", "--quiet", "--message=check")
    return {**body, "base_commit": git(repo, "rev-parse", "HEAD")}


@pytest.mark.parametrize("during", ["agent", "checks"])
def test_a_run_that_is_stopped_has_the_state_of_one_that_is_not(
    tmp_path: Path, run_body: dict[str, object], during: str
) -> None:
    works = tmp_path / "works"
    # Slow only where the run is to be stopped, and until then the same run.
    slow = f"test -e {tmp_path}/quick || {{ touch {works}; sleep 60; }}"
    body = with_a_check(run_body, slow if during == "checks" else "true")
    body["task"] = f"touch made; {slow if during == 'agent' else 'true'}"
    with service(tmp_path) as client:
        run_id = started(client, body)
        deadline = time.monotonic() + 30
        while not works.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert client.post(f"/v1/runs/{run_id}/stop").status_code == 202
        assert ended(client, run_id)["status"] == "stopped"
        stopped = record(client, run_id)["state"]
        (tmp_path / "quick").touch()
        whole = started(client, body)
        assert ended(client, whole)["status"] == "succeeded"

        assert stopped == record(client, whole)["state"]
    assert [name for name in stopped if stopped[name]["value"] is None] == ["skills"]


def test_a_run_that_is_stopped_before_its_turn_says_that_it_had_no_box(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    backend = Held()
    with service(tmp_path, backend=backend) as client:
        for _ in range(2):  # as many as the service runs at once
            started(client, run_body)
        waiting = started(client, run_body)
        assert client.post(f"/v1/runs/{waiting}/stop").json()["status"] == "stopped"
        state = record(client, waiting)["state"]
        backend.go.set()

    box = ("start_commit", "microbox_version", "agent_image", "toolchains")
    for name in (*box, "models", "model_upstream"):
        assert state[name] == {
            "value": None,
            "unknown": "the run ended before a box was started",
        }, name
    assert state["amp_commit"] == {"value": COMMIT}


def test_a_run_that_reaches_the_time_limit_its_caller_set_has_the_state_of_one_that_does_not(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    with service(tmp_path) as client:
        limited = started(client, {**run_body, "task": "sleep 30", "time_limit_seconds": 1})
        whole = started(client, run_body)
        assert ended(client, limited)["status"] == "limit_reached"
        ended(client, whole)

        assert record(client, limited)["state"] == record(client, whole)["state"]


def test_a_killed_run_has_the_record(tmp_path: Path, run_body: dict[str, object]) -> None:
    backend = Held()
    with service(tmp_path, backend=backend) as client:
        run_id = started(client, run_body)
        client.post("/v1/kill", json={})
        backend.go.set()
        assert ended(client, run_id)["status"] == "killed"
        state = record(client, run_id)["state"]

    assert state["agent_image"]["value"] is None
    assert state["agent_image"]["unknown"]
    assert state["agent_definition"]["value"]["name"] == "claude-code"


def test_a_run_keeps_its_record_over_a_restart_of_the_service(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    store, backend = InMemoryObjectStore(), Held()
    with service(tmp_path, store=store, backend=backend) as client:
        run_id = started(client, run_body)
        # A service that starts where this one still runs stands in for the one after a crash.
        with service(tmp_path, store=store) as restarted:
            assert restarted.get(f"/v1/runs/{run_id}").status_code == 404
            state = record(restarted, run_id)["state"]
        backend.go.set()

    assert state["amp_commit"] == {"value": COMMIT}
    box = ("start_commit", "microbox_version", "agent_image", "toolchains")
    for name in (*box, "models", "model_upstream"):
        assert state[name]["value"] is None, name
        assert "restarted" in state[name]["unknown"], name


@pytest.mark.parametrize("run_id", ["20261225T000000Z-0123456789abcdef", "..", "nonsense"])
def test_a_run_nobody_had_has_none(tmp_path: Path, run_id: str) -> None:
    with service(tmp_path) as client:
        answer = client.get(f"/v1/runs/{run_id}/outputs/factory_state")

    assert answer.status_code == 404


def test_the_record_holds_nothing_the_caller_or_the_agent_wrote(
    tmp_path: Path, run_body: dict[str, object]
) -> None:
    body = {**run_body, "task": "echo dummy-planted-secret-0000 > made.txt"}
    with service(tmp_path) as client:
        run_id = started(client, body)
        ended(client, run_id)
        text = json.dumps(record(client, run_id))

    for written in ("dummy-planted", "made.txt", str(body["workspace_repository"])):
        assert written not in text


def test_every_field_is_documented() -> None:
    from .test_run_interface import names, table

    [schema, run, state] = [names(row["Field"]) for row in table("Factory state")]
    assert (schema, run, state) == (["schema_version"], ["run_id"], ["state"])
    documented = [names(row["In `state`"])[0] for row in table("What `state` holds")]
    from amp_sandbox_service.factory_state import FIELDS

    assert documented == list(FIELDS)
