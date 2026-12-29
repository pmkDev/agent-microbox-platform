"""Large outputs go after a time, small facts stay: at the service's HTTP interface, with the
fake backend and a run store on a filesystem (T1).

A run's age is in its id, so a test makes an old run by giving it an old id.
"""

import json
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from amp_common.ids import new_run_id
from amp_exporter.metrics import RunHistoryCollector
from amp_exporter.store import SandboxServiceRunStore
from amp_sandbox.fake import FakeBackend
from amp_sandbox.testing.contract import commit_all
from amp_sandbox_service.app import create_app
from amp_sandbox_service.server import main as server_main
from amp_sandbox_service.storage import FilesystemObjectStore, ObjectStore
from prometheus_client import CollectorRegistry, generate_latest
from starlette.testclient import TestClient

KEEP = timedelta(days=90)
Service = Callable[..., AbstractContextManager[TestClient]]
Tree = dict[str, bytes]


def aged(days: float) -> str:
    """The id of a run that was accepted so many days ago."""
    return new_run_id(datetime.now(UTC) - timedelta(days=days))


@pytest.fixture
def store_dir(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def service(agents_file: Path, store_dir: Path) -> Service:
    """A service on the run store, as after each start. Its runs get the id ``run_id``."""

    def start(
        *,
        run_id: str = "",
        keep: timedelta | None = KEEP,
        store: ObjectStore | None = None,
        cleanup_interval_s: float = 0.01,
    ) -> TestClient:
        app = create_app(
            agents_file=agents_file,
            backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
            store=store or FilesystemObjectStore(store_dir),
            run_id=lambda: run_id,
            keep_outputs=keep,
            cleanup_interval_s=cleanup_interval_s,
        )
        return TestClient(app, base_url="http://127.0.0.1")

    return start


@pytest.fixture
def body(workspace: tuple[str, str]) -> dict[str, object]:
    """A run that leaves every output: its agent changes a file, and one of its two checks
    does not pass."""
    repository = Path(workspace[0].removeprefix("file://"))
    (repository / ".amp.toml").write_text(
        '[checks]\ntests = "echo 1 failed; exit 1"\nquiet = "true"\n'
    )
    return {
        "agent": "claude-code",
        "workspace_repository": workspace[0],
        "base_commit": commit_all(repository, "with checks"),
        "task": "echo changed > README.md",
        "scenario": "coding-task",
    }


def soon(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def ended(client: TestClient, run_id: str) -> dict[str, Any]:
    soon(lambda: client.get(f"/v1/runs/{run_id}").json()["status"] != "running")
    return client.get(f"/v1/runs/{run_id}").json()


def tree(directory: Path) -> Tree:
    """Everything below ``directory``, links as what they point to."""
    return {
        str(path.relative_to(directory)): f"link to {path.readlink()}".encode()
        if path.is_symlink()
        else path.read_bytes()
        if path.is_file()
        else b"directory"
        for path in directory.rglob("*")
    }


def recorded(service: Service, body: dict[str, object], run_id: str) -> dict[str, Any]:
    """The run ``run_id`` as a service from before this change left it."""
    with service(run_id=run_id, keep=None) as client:
        assert client.post("/v1/runs", json=body).json()["run_id"] == run_id
        return ended(client, run_id)


def test_after_the_time_only_the_large_outputs_of_a_run_are_gone(
    service: Service, store_dir: Path, body: dict[str, object]
) -> None:
    old = aged(91)
    recorded(service, body, old)
    before = tree(store_dir / "runs" / old)
    assert {"patch.diff", "log.jsonl", "checks.jsonl"} <= before.keys()

    with service():
        soon(lambda: not (store_dir / "runs" / old / "patch.diff").exists())
        soon(lambda: not (store_dir / "runs" / old / "log.jsonl").exists())

    after = tree(store_dir / "runs" / old)
    kept = {"events.jsonl", "summary.json", "run.json", "factory-state.json"}
    assert after.keys() == kept | {"checks.jsonl", "removed.json"}
    assert {name: after[name] for name in kept} == {name: before[name] for name in kept}
    # Of the checks, only what they printed.
    entries = [json.loads(line) for line in (store_dir / "runs" / old / "checks.jsonl").open()]
    was = [json.loads(line) for line in before["checks.jsonl"].splitlines()]
    removed_at = json.loads(after["removed.json"])["removed_at"]
    assert was[0]["output"] == "1 failed\n"
    assert entries == [
        {**was[0], "output": "", "omitted_bytes": 9, "output_removed_at": removed_at},
        was[1],
    ]


REMOVED = ("outputs/patch", "outputs/log", "log")


def test_a_run_says_when_its_outputs_were_removed(
    service: Service, body: dict[str, object]
) -> None:
    run_id = aged(91)
    started = datetime.now(UTC).replace(microsecond=0)
    with service(run_id=run_id) as client:
        client.post("/v1/runs", json=body)
        # The run says so before the first output goes, and what its checks printed goes last.
        checks = f"/v1/runs/{run_id}/outputs/checks"
        soon(lambda: "output_removed_at" in client.get(checks).text)
        run = client.get(f"/v1/runs/{run_id}").json()
        refusals = [client.get(f"/v1/runs/{run_id}/{path}") for path in REMOVED]
        [entry, _] = client.get(checks).text.splitlines()
        never_there = client.get(f"/v1/runs/{run_id}/outputs/nothing")

    removed_at = run["outputs_removed_at"]
    assert started <= datetime.fromisoformat(removed_at) <= datetime.now(UTC)
    assert run["status"] == "succeeded"
    assert {name for name, place in run["outputs"].items() if place is None} == {"patch", "log"}
    # The results stay in the run too.
    assert [check["result"] for check in run["checks"]] == ["failed", "passed"]
    assert json.loads(entry)["output_removed_at"] == removed_at
    for refusal in refusals:
        assert (refusal.status_code, refusal.json()["code"]) == (404, "output_removed")
        assert refusal.json()["removed_at"] == removed_at
        assert removed_at in refusal.json()["error"]
    assert never_there.json()["code"] == "unknown_output"


def test_a_run_of_an_earlier_service_says_it_too(
    service: Service, body: dict[str, object], store_dir: Path
) -> None:
    run_id = aged(91)
    recorded(service, body, run_id)
    with service() as client:
        soon(lambda: not (store_dir / "runs" / run_id / "log.jsonl").exists())
        removed_at = json.loads((store_dir / "runs" / run_id / "removed.json").read_bytes())[
            "removed_at"
        ]
        refusals = [client.get(f"/v1/runs/{run_id}/{path}") for path in REMOVED]
        run = client.get(f"/v1/runs/{run_id}")
        state = client.get(f"/v1/runs/{run_id}/outputs/factory_state")

    for refusal in refusals:
        assert (refusal.status_code, refusal.json()["code"]) == (404, "output_removed")
        assert refusal.json()["removed_at"] == removed_at
    # As after every restart, the service does not have the run itself, but says why.
    assert (run.status_code, run.json()["code"]) == (404, "unknown_run")
    assert removed_at in run.json()["error"]
    assert state.json()["run_id"] == run_id


def test_an_output_that_a_run_never_had_was_not_removed(
    service: Service, body: dict[str, object]
) -> None:
    run_id = aged(91)
    with service(run_id=run_id) as client:
        client.post("/v1/runs", json={**body, "task": "true"})
        soon(lambda: client.get(f"/v1/runs/{run_id}").json()["outputs_removed_at"])
        patch = client.get(f"/v1/runs/{run_id}/outputs/patch")
        log = client.get(f"/v1/runs/{run_id}/outputs/log")

    assert (patch.json()["code"], log.json()["code"]) == ("unknown_output", "output_removed")


@pytest.mark.parametrize("path", REMOVED)
def test_an_output_that_goes_while_it_is_asked_for_was_removed(
    service: Service, store_dir: Path, body: dict[str, object], path: str
) -> None:
    run_id = aged(91)
    asked = threading.Event()

    class RemovedJustNow(FilesystemObjectStore):
        """The cleanup finds nothing until somebody reads a large output, and is faster."""

        def folders(self, prefix: str) -> frozenset[str]:
            return super().folders(prefix) if asked.is_set() else frozenset()

        def _overtaken(self, key: str) -> None:
            if key.endswith(("patch.diff", "log.jsonl")):
                asked.set()
                soon(lambda: not (store_dir / key).exists())

        def get(self, key: str) -> bytes:
            self._overtaken(key)
            return super().get(key)

        def open(self, key: str) -> BinaryIO:
            self._overtaken(key)
            return super().open(key)

    with service(run_id=run_id, store=RemovedJustNow(store_dir)) as client:
        client.post("/v1/runs", json=body)
        assert ended(client, run_id)["outputs_removed_at"] is None
        answer = client.get(f"/v1/runs/{run_id}/{path}")

    assert (answer.status_code, answer.json()["code"]) == (404, "output_removed")


def exported(store_dir: Path) -> str:
    """Everything the exporter says of the stored runs."""
    collector = RunHistoryCollector(SandboxServiceRunStore(store_dir))
    collector.refresh()
    registry = CollectorRegistry()
    registry.register(collector)
    return generate_latest(registry).decode()


def test_the_exporter_says_the_same_of_cleaned_up_runs(
    service: Service, store_dir: Path, body: dict[str, object]
) -> None:
    """Its drift baselines, and its counters too: they never go down."""
    old = [aged(days) for days in (95, 94, 93)]
    newest = aged(1)
    for run_id, host in zip([*old, newest], ("a", "a", "b", "b"), strict=True):
        task = f"curl -s -m 5 http://{host}.example/; echo changed > README.md"
        assert recorded(service, {**body, "task": task}, run_id)["status"] == "succeeded"
    before = exported(store_dir)

    with service():
        soon(lambda: not list((store_dir / "runs").glob("*/log.jsonl"))[1:])

    assert (store_dir / "runs" / newest / "log.jsonl").exists()
    assert exported(store_dir) == before
    coding = 'scenario="coding-task"'
    assert f"amp_drift_baseline_runs{{{coding}}} 3.0" in before
    assert f'amp_drift_baseline_mean{{{coding},signal="denied_hosts"}} 1.0' in before
    # The newest run's host is not new, because the old ones' are still known.
    assert f'amp_drift_latest{{run_id="{newest}",{coding},signal="first_seen_hosts"}} 0.0' in before
    assert 'amp_microbox_denials_total{destination="a.example",kind="dns"} 2.0' in before


# --- A running run is never touched ------------------------------------------------------


class Watched(FilesystemObjectStore):
    """Notes each time the cleanup looks, and the run's status before each deletion."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.looks = 0
        self.deleted_while: list[str] = []
        self.status: Callable[[], str] = lambda: "unknown"

    def folders(self, prefix: str) -> frozenset[str]:
        self.looks += 1
        return super().folders(prefix)

    def delete(self, key: str) -> None:
        self.deleted_while.append(self.status())
        super().delete(key)

    def looked_again(self) -> None:
        """Returns after one whole look, from its start to its end."""
        seen = self.looks
        soon(lambda: self.looks >= seen + 2)


@pytest.mark.parametrize("phase", ["agent", "checks"])
@pytest.mark.parametrize("end", ["by itself", "stop", "kill"])
def test_a_running_run_is_never_touched_however_it_ends(
    service: Service,
    store_dir: Path,
    tmp_path: Path,
    workspace: tuple[str, str],
    phase: str,
    end: str,
) -> None:
    """The cleanup looks all the time, and the run's id is older than any time to keep."""
    gate, begun = tmp_path / "gate", tmp_path / "begun"
    wait = f"touch {begun}; while [ ! -e {gate} ]; do sleep 0.02; done"
    repository = Path(workspace[0].removeprefix("file://"))
    check = wait if phase == "checks" else "true"
    (repository / ".amp.toml").write_text(f'[checks]\ntests = "{check}"\n')
    body = {
        "agent": "claude-code",
        "workspace_repository": workspace[0],
        "base_commit": commit_all(repository, "with a check"),
        "task": f"echo changed > README.md; {wait if phase == 'agent' else 'true'}",
    }
    run_id = aged(1000)
    folder = store_dir / "runs" / run_id
    store = Watched(store_dir)
    with service(run_id=run_id, store=store) as client:
        path = f"/v1/runs/{run_id}"
        store.status = lambda: str(client.get(path).json()["status"])
        client.post("/v1/runs", json=body)
        soon(begun.exists)
        # As while the service writes an output.
        (folder / ".partial-abcd1234").write_text("half")
        before = tree(folder)
        for _ in range(5):
            store.looked_again()
        running = client.get(path).json()
        assert tree(folder) == before
        assert "log.jsonl" in before
        if phase == "checks":
            assert "+changed" in client.get(f"{path}/outputs/patch").text

        if end == "by itself":
            gate.touch()
        else:
            client.post(f"{path}/stop" if end == "stop" else "/v1/kill")
        run = ended(client, run_id)
        soon(lambda: client.get(path).json()["outputs_removed_at"])
        store.looked_again()

    assert (running["status"], running["outputs_removed_at"]) == ("running", None)
    status = {"by itself": "succeeded", "stop": "stopped", "kill": "killed"}[end]
    assert run["status"] == status
    # What it stored last was stored before the first deletion.
    assert set(store.deleted_while) == {status}
    assert not (folder / "log.jsonl").exists()
    assert not (folder / ".partial-abcd1234").exists()


def test_a_run_that_starts_while_the_cleanup_works_is_not_touched(
    service: Service, store_dir: Path, body: dict[str, object], tmp_path: Path
) -> None:
    """Between listing the runs and deleting: the new run is there, and has an old id."""
    old, new = "20250101T000000Z-0000000000000001", "20250101T000000Z-0000000000000002"
    recorded(service, body, old)
    in_the_middle, go_on = threading.Event(), threading.Event()

    class Slow(FilesystemObjectStore):
        def folders(self, prefix: str) -> frozenset[str]:
            return super().folders(prefix) | {new}

        def delete(self, key: str) -> None:
            if old in key:
                in_the_middle.set()
                assert go_on.wait(20)
            super().delete(key)

    gate, begun = tmp_path / "gate", tmp_path / "begun"
    task = f"touch {begun}; while [ ! -e {gate} ]; do sleep 0.02; done"
    with service(run_id=new, store=Slow(store_dir)) as client:
        assert in_the_middle.wait(20)
        client.post("/v1/runs", json={**body, "task": task})
        soon(begun.exists)
        before = tree(store_dir / "runs" / new)
        go_on.set()
        soon(lambda: not (store_dir / "runs" / old / "log.jsonl").exists())
        time.sleep(0.2)
        assert tree(store_dir / "runs" / new) == before
        gate.touch()
        assert ended(client, new)["status"] == "succeeded"


def incomplete(store_dir: Path, run_id: str) -> Path:
    """What a service leaves of a run that it was still checking when it was killed."""
    folder = store_dir / "runs" / run_id
    folder.mkdir(parents=True)
    metadata = {"amp_run_metadata": 1, "run_id": run_id, "scenario": None, "status": "running"}
    (folder / "run.json").write_text(json.dumps(metadata))
    (folder / "factory-state.json").write_text("{}")
    (folder / "patch.diff").write_text("diff")
    (folder / "log.jsonl").write_text("")
    return folder


def test_a_run_whose_service_crashed_is_kept_its_whole_time_and_then_cleaned_up(
    service: Service, store_dir: Path
) -> None:
    """Its record says ``running`` for ever, but nothing of it runs: a service works on a run
    store alone, and destroys the sandboxes it finds when it starts."""
    young, old = incomplete(store_dir, aged(89)), incomplete(store_dir, aged(91))
    for folder in (young, old):
        # It was killed while it wrote an output.
        (folder / ".partial-abcd1234").write_text("diff")
    before = tree(young)
    record = (old / "run.json").read_bytes()
    store = Watched(store_dir)

    with service(store=store):
        soon(lambda: not (old / "log.jsonl").exists())
        store.looked_again()

    assert tree(young) == before
    assert tree(old).keys() == {"run.json", "factory-state.json", "removed.json"}
    assert (old / "run.json").read_bytes() == record


# --- Nothing else is deleted -------------------------------------------------------------


def test_nothing_but_a_run_s_own_large_outputs_is_deleted(
    service: Service, store_dir: Path, tmp_path: Path
) -> None:
    def fill(folder: Path) -> None:
        folder.mkdir(parents=True)
        for name in ("patch.diff", "log.jsonl"):
            (folder / name).write_text(name)
        (folder / "checks.jsonl").write_text('{"output": "x", "omitted_bytes": 0}\n')

    runs = store_dir / "runs"
    elsewhere = tmp_path / "elsewhere"
    fill(elsewhere)
    # Folders that are no run's, or no folder.
    for name in (
        "20250101T000000Z",
        "20250101T000000Z-0123456789abcdef.bak",
        "20250101T000000Z-0123456789abcdef\n",
        "20251301T000000Z-0123456789abcdef",  # month 13
        "\u0662\u0660\u0662\u06650101T000000Z-0123456789abcdef",  # digits, but not ASCII's
        "..20250101T000000Z-0123456789abcdef",
        "patch.diff",
    ):
        fill(runs / name)
    (runs / aged(200)).symlink_to(elsewhere)
    (runs / aged(201)).write_text("a file")
    fill(store_dir / aged(202))
    # In a run's folder: links, a folder, and names that only look like an output's.
    odd = runs / aged(203)
    odd.mkdir()
    (odd / "patch.diff").symlink_to(elsewhere / "patch.diff")
    (odd / "checks.jsonl").symlink_to(elsewhere / "checks.jsonl")
    fill(odd / "log.jsonl")
    (odd / ".partial-link").symlink_to(elsewhere / "patch.diff")
    fill(odd / ".partial-folder")
    (odd / "patch.diff.orig").write_text("x")
    before, outside = tree(store_dir), tree(elsewhere)
    old = runs / aged(204)
    fill(old)

    with service():
        soon(lambda: not (old / "log.jsonl").exists())
        shutil.rmtree(old)

    assert tree(store_dir) == before
    assert tree(elsewhere) == outside


def test_a_store_whose_runs_are_a_link_is_left_alone(
    service: Service, store_dir: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    incomplete(elsewhere, aged(91))
    store_dir.mkdir()
    (store_dir / "runs").symlink_to(elsewhere / "runs")
    before = tree(elsewhere)
    store = Watched(store_dir)

    with service(store=store):
        store.looked_again()

    assert tree(elsewhere) == before


# --- When something goes wrong -----------------------------------------------------------


def test_a_removal_that_was_cut_off_is_completed_and_keeps_its_time(
    service: Service, store_dir: Path
) -> None:
    folder = incomplete(store_dir, aged(91))
    record = {
        "amp_outputs_removed": 1,
        "run_id": folder.name,
        "removed_at": "2026-01-02T03:04:05Z",
        "outputs": ["log", "patch"],
    }
    (folder / "removed.json").write_text(json.dumps(record))
    (folder / "patch.diff").unlink()

    with service() as client:
        soon(lambda: not (folder / "log.jsonl").exists())
        refusal = client.get(f"/v1/runs/{folder.name}/outputs/patch").json()

    assert refusal["removed_at"] == "2026-01-02T03:04:05Z"


def test_a_deletion_that_fails_is_tried_again_and_holds_up_no_other_run(
    service: Service, store_dir: Path
) -> None:
    first, second = incomplete(store_dir, aged(92)), incomplete(store_dir, aged(91))
    failures = iter([True])

    class Failing(FilesystemObjectStore):
        def delete(self, key: str) -> None:
            if first.name in key and next(failures, False):
                raise OSError("Input/output error")
            super().delete(key)

    with service(store=Failing(store_dir)):
        soon(lambda: not (first / "patch.diff").exists() and not (second / "log.jsonl").exists())
        soon(lambda: not (first / "log.jsonl").exists())


@pytest.mark.parametrize("last", range(6))
def test_a_removal_cut_off_anywhere_is_recorded_and_completed(
    service: Service, store_dir: Path, body: dict[str, object], last: int
) -> None:
    """The service dies after ``last`` changes to the store; the next one does the rest."""
    run_id = aged(91)
    recorded(service, body, run_id)
    folder = store_dir / "runs" / run_id
    (folder / ".partial-abcd1234").write_text("half")
    before = tree(folder)
    died = threading.Event()

    class Dying(FilesystemObjectStore):
        changes = 0

        def _change(self) -> None:
            if self.changes == last:
                died.set()
                raise OSError("the service is gone")
            self.changes += 1

        def put(self, key: str, data: bytes) -> None:
            self._change()
            super().put(key, data)

        def delete(self, key: str) -> None:
            self._change()
            super().delete(key)

    with service(store=Dying(store_dir)):
        soon(lambda: died.is_set() or "output_removed_at" in (folder / "checks.jsonl").read_text())
    between = tree(folder)
    if any(between.get(name) != before[name] for name in ("patch.diff", "log.jsonl")):
        assert "removed.json" in between

    with service():
        soon(lambda: "output_removed_at" in (folder / "checks.jsonl").read_text())

    after = tree(folder)
    assert after.keys() == before.keys() - {"patch.diff", "log.jsonl", ".partial-abcd1234"} | {
        "removed.json"
    }
    assert after["removed.json"] == between.get("removed.json", after["removed.json"])
    assert json.loads(after["checks.jsonl"].splitlines()[0])["output"] == ""


def test_checks_that_cannot_be_written_do_not_hold_up_the_larger_outputs(
    service: Service, store_dir: Path, body: dict[str, object]
) -> None:
    """On a disk so full that only the small record fits."""
    run_id = aged(91)
    recorded(service, body, run_id)
    folder = store_dir / "runs" / run_id
    checks = (folder / "checks.jsonl").read_bytes()

    class AlmostFull(FilesystemObjectStore):
        def put(self, key: str, data: bytes) -> None:
            if key.endswith("checks.jsonl"):
                raise OSError("No space left on device")
            super().put(key, data)

    with service(store=AlmostFull(store_dir)):
        soon(lambda: not (folder / "patch.diff").exists())
        soon(lambda: not (folder / "log.jsonl").exists())

    assert (folder / "checks.jsonl").read_bytes() == checks


def test_nothing_is_deleted_that_could_not_be_recorded(service: Service, store_dir: Path) -> None:
    folder = incomplete(store_dir, aged(91))
    before = tree(folder)
    tried = threading.Event()

    class Full(FilesystemObjectStore):
        def put(self, key: str, data: bytes) -> None:
            tried.set()
            raise OSError("No space left on device")

    store = Full(store_dir)
    with service(store=store):
        assert tried.wait(20)

    assert tree(folder) == before


def test_checks_that_cannot_be_read_stay_as_they_are(service: Service, store_dir: Path) -> None:
    folder = incomplete(store_dir, aged(91))
    (folder / "checks.jsonl").write_text('{"name": "tests", "output": "half')

    with service():
        soon(lambda: not (folder / "log.jsonl").exists())

    assert (folder / "checks.jsonl").read_text() == '{"name": "tests", "output": "half'


# --- The setting -------------------------------------------------------------------------


def test_a_shorter_time_is_the_operator_s_choice(service: Service, store_dir: Path) -> None:
    young, old = incomplete(store_dir, aged(6.9)), incomplete(store_dir, aged(7.1))
    store = Watched(store_dir)

    with service(keep=timedelta(days=7), store=store):
        soon(lambda: not (old / "log.jsonl").exists())
        store.looked_again()

    assert (young / "log.jsonl").exists()


@pytest.mark.parametrize(
    ("options", "kept"),
    [
        pytest.param([], {29, 31, 89}, id="default"),
        pytest.param(["--keep-outputs-days", "30"], {29}, id="30-days"),
        pytest.param(["--keep-outputs-days", "0"], {29, 31, 89, 91, 5000}, id="switched-off"),
    ],
)
def test_the_command_takes_the_days_and_0_switches_it_off(
    monkeypatch: pytest.MonkeyPatch,
    agents_file: Path,
    store_dir: Path,
    options: list[str],
    kept: set[int],
) -> None:
    folders = {days: incomplete(store_dir, aged(days)) for days in (29, 31, 89, 91, 5000)}

    def remaining() -> set[int]:
        return {days for days, folder in folders.items() if (folder / "log.jsonl").exists()}

    def serve(app: Any, **_: object) -> None:
        """Instead of uvicorn, until the service has looked for old runs."""
        with TestClient(app, base_url="http://127.0.0.1"):
            soon(lambda: remaining() <= kept)
            time.sleep(0.3)

    def nothing(*_: object) -> None:
        """What would stay with this process: the store's lock, and a signal handler."""

    monkeypatch.setattr("amp_sandbox_service.server.uvicorn.run", serve)
    monkeypatch.setattr("amp_sandbox_service.server.signal.signal", nothing)
    monkeypatch.setattr(FilesystemObjectStore, "wait_until_alone", nothing)
    server_main(["--agents", str(agents_file), "--store-dir", str(store_dir), *options])

    assert remaining() == kept


@pytest.mark.parametrize("days", ["-1", "", "1.5", "forever", "36501"])
def test_the_command_refuses_days_that_are_none(
    agents_file: Path, store_dir: Path, capsys: pytest.CaptureFixture[str], days: str
) -> None:
    folder = incomplete(store_dir, aged(5000))

    with pytest.raises(SystemExit) as refused:
        server_main(
            [
                *("--agents", str(agents_file), "--store-dir", str(store_dir)),
                f"--keep-outputs-days={days}",
            ]
        )

    assert refused.value.code == 2
    assert "--keep-outputs-days" in capsys.readouterr().err
    assert (folder / "log.jsonl").exists()
