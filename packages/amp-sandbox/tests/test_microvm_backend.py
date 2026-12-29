"""The microVM backend's protocol with the API server (T1), against an in-memory API.

The fake API keeps Jobs, ConfigMaps and pods as the API server would and, when a Job is
created, gives it a pod whose ``microbox`` container ends with a log the test chooses.
It checks what the backend sends (paths, objects, label selectors) and what it makes of
the answers. That Kubernetes runs the pod as asked is T2's (``t2_microvm_backend.py``).
"""

import dataclasses
import hashlib
import json
import os
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    Check,
    CheckResult,
    CheckStatus,
    PiiCounts,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxGoneError,
)
from amp_sandbox.handover import HandoverDirectory
from amp_sandbox.jobs import LABEL_OWNER, LABEL_SANDBOX, input_name
from amp_sandbox.kubernetes import Answer, KubernetesApi, KubernetesError
from amp_sandbox.microvm import (
    MicroVMBackend,
    MicroVMConfig,
)
from amp_sandbox.microvm_runner import Outcome, result_line
from amp_sandbox.package_fetch import run_fetch
from amp_sandbox.testing.contract import commit_all, commit_large_similar_files, git
from amp_sandbox.testing.packages_contract import INICONFIG_URL, config, python_project
from amp_sandbox.testing.registry import STAND_INS, Registry, sha256
from amp_sandbox.testing.registry import Answer as File
from amp_sandbox.workspace import bundle_commit, bundle_start_commit

CONFIG = MicroVMConfig.from_toml(
    """
namespace = "amp-runs"
runner_image = "localhost/amp/microvm-runner:src-test"
forwarder_image = "localhost/amp/forwarder:src-test"
runner_uid = 10001
policy_canary = "10.0.0.4:6443"

[images.scripted]
microbox_image = "microbox-base"
agent_uid = 1000
"""
)
AGENT = AgentDefinition(
    "scripted",
    "scripted",
    ("amp-forwarder",),
    "key-proxy",
)
Pod = Callable[[str], dict[str, Any]]
MakeBackend = Callable[..., MicroVMBackend]


def ended_pod(name: str) -> dict[str, Any]:
    return {
        "status": {
            "phase": "Succeeded",
            "initContainerStatuses": [
                {"name": "gate", "state": {"terminated": {"exitCode": 0}}},
                {"name": "forwarder", "state": {"terminated": {"exitCode": 0}}},
            ],
            "containerStatuses": [{"name": "microbox", "state": {"terminated": {"exitCode": 0}}}],
        }
    }


def unschedulable_pod(name: str) -> dict[str, Any]:
    return {
        "status": {
            "phase": "Pending",
            "conditions": [
                {
                    "type": "PodScheduled",
                    "status": "False",
                    "reason": "Unschedulable",
                    "message": "0/1 nodes are available: 1 Insufficient devic.es/kvm.",
                }
            ],
        }
    }


def running_pod(name: str) -> dict[str, Any]:
    return {
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "microbox", "state": {"running": {}}}],
        }
    }


class FakeApi(KubernetesApi):
    def __init__(
        self,
        pod_status: Pod,
        microbox_log: str,
        *,
        refuse_config_maps: bool = False,
        forwarder_log: str = '{"event":"stopped"}\n',
    ) -> None:
        super().__init__("http://fake.invalid")
        self.pod_status = pod_status
        self.microbox_log = microbox_log
        self.forwarder_log = forwarder_log
        self.refuse_config_maps = refuse_config_maps
        self.jobs: dict[str, dict[str, Any]] = {}
        self.config_maps: dict[str, dict[str, Any]] = {}
        self.pods: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.largest_log = 0
        self.lock = threading.Lock()

    def call(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        query: dict[str, str] | None = None,
        timeout_s: float | None = None,
    ) -> Answer:
        with self.lock:
            self.calls.append((method, path))
            return self._answer(method, path, cast(dict[str, Any] | None, body), query or {})

    def _answer(
        self, method: str, path: str, body: dict[str, Any] | None, query: dict[str, str]
    ) -> Answer:
        jobs = "/apis/batch/v1/namespaces/amp-runs/jobs"
        pods = "/api/v1/namespaces/amp-runs/pods"
        config_maps = "/api/v1/namespaces/amp-runs/configmaps"
        if (method, path) == ("POST", jobs):
            assert body is not None
            name = body["metadata"]["name"]
            body["metadata"]["uid"] = f"uid-{name}"
            self.jobs[name] = body
            labels = body["spec"]["template"]["metadata"]["labels"]
            self.pods[f"{name}-pod"] = {
                "metadata": {"name": f"{name}-pod", "labels": labels},
                **self.pod_status(name),
            }
            return _json(201, body)
        if (method, path) == ("POST", config_maps):
            assert body is not None
            if self.refuse_config_maps:
                return _json(422, {"message": "too large"})
            self.config_maps[body["metadata"]["name"]] = body
            return _json(201, body)
        if method == "GET" and path in (jobs, pods):
            store = self.jobs if path == jobs else self.pods
            selected = [o for o in store.values() if _selected(o, query.get("labelSelector", ""))]
            return _json(200, {"items": selected})
        if method == "GET" and path.startswith(f"{jobs}/"):
            job = self.jobs.get(path.rsplit("/", 1)[1])
            return _json(200, job) if job else _json(404, {"message": "not found"})
        if method == "GET" and path.startswith(f"{pods}/") and path.endswith("/log"):
            container = query["container"]
            log = (self.microbox_log if container == "microbox" else self.forwarder_log).encode()
            lines = log.splitlines(keepends=True)[-int(query.get("tailLines", len(log))) :]
            log = b"".join(lines)[: int(query.get("limitBytes", len(log)))]
            self.largest_log = max(self.largest_log, len(log))
            return Answer(200, log)
        if method == "DELETE" and path.startswith(f"{jobs}/"):
            return _json(200 if self.jobs.pop(path.rsplit("/", 1)[1], None) else 404, {})
        if method == "DELETE" and path == pods:
            for name in [n for n, o in self.pods.items() if _selected(o, query["labelSelector"])]:
                del self.pods[name]
            return _json(200, {})
        if method == "DELETE" and path.startswith(f"{config_maps}/"):
            return _json(200 if self.config_maps.pop(path.rsplit("/", 1)[1], None) else 404, {})
        raise AssertionError(f"unexpected call {method} {path}")


def _json(status: int, document: object) -> Answer:
    return Answer(status, json.dumps(document).encode())


def _selected(item: dict[str, Any], selector: str) -> bool:
    labels = cast(dict[str, str], item["metadata"].get("labels") or {})
    wanted = dict(part.split("=", 1) for part in urllib.parse.unquote(selector).split(",") if part)
    return all(labels.get(k) == v for k, v in wanted.items())


def succeeded_log(run_id: str) -> str:
    outcome = Outcome(run_id, runner_uid=10001)
    outcome.events = [
        {"schema_version": 1, "run_id": run_id, "ts": "t", "type": "run_started"},
        {
            "schema_version": 1,
            "run_id": run_id,
            "ts": "t",
            "type": "run_finished",
            "status": "succeeded",
            "exit_code": 0,
            "duration_ms": 9,
            "denials": {"dns": 0, "tcp": 0, "secret_violation": 0},
        },
    ]
    outcome.patch = b"diff --git a/x b/x\n"
    return f"some runner output\n{result_line(outcome.document())}\n"


@pytest.fixture
def request_(tmp_path: Path) -> RunRequest:
    repo = tmp_path / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    return RunRequest(
        run_id="run-1",
        agent=AGENT,
        workspace_repository=repo.as_uri(),
        base_commit=git(repo, "rev-parse", "HEAD").strip(),
        task="true",
    )


@pytest.fixture
def storage(tmp_path: Path) -> Path:
    """The hand-over storage."""
    directory = tmp_path / "handover"
    directory.mkdir()
    return directory


@pytest.fixture
def backend(storage: Path) -> MakeBackend:
    def make(api: FakeApi, **kwargs: float) -> MicroVMBackend:
        return MicroVMBackend(
            api=api,
            config=CONFIG,
            handover=HandoverDirectory(storage),
            wall_clock_limit_s=60,
            poll_interval_s=0.01,
            **kwargs,
        )

    return make


def test_a_run_goes_through_a_job_its_input_and_the_runners_result(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    api = FakeApi(ended_pod, succeeded_log("run-1"))
    microvm = backend(api)

    sandbox = microvm.start(request_)
    job = api.jobs[sandbox]
    config_map = api.config_maps[input_name(sandbox)]
    assert job["metadata"]["labels"][LABEL_OWNER] == "amp-sandbox-service"
    assert config_map["immutable"] is True
    assert config_map["metadata"]["ownerReferences"][0]["uid"] == f"uid-{sandbox}"
    run = json.loads(config_map["data"]["run.json"])
    assert (run["microbox_image"], run["agent_uid"], run["wall_clock_limit_ms"]) == (
        "microbox-base",
        1000,
        60_000,
    )
    # The workspace is in the hand-over storage, under the sandbox's name, and only there.
    assert "binaryData" not in config_map
    [stored] = storage.rglob("*.bundle")
    assert stored == storage / sandbox / "workspace.bundle"
    assert bundle_commit(stored) == request_.base_commit
    assert microvm.live() == {sandbox}

    result = microvm.exec(sandbox)
    outputs = microvm.collect(sandbox)

    assert result.limit_reached is False
    assert outputs.summary.status is RunStatus.SUCCEEDED
    assert outputs.patch == b"diff --git a/x b/x\n"
    assert microvm.report(sandbox).runner_uid == 10001
    microvm.destroy(sandbox)
    assert microvm.live() == frozenset()
    assert not api.jobs
    assert not api.pods
    assert not api.config_maps
    assert not list(storage.iterdir())
    with pytest.raises(SandboxGoneError):
        microvm.collect(sandbox)
    microvm.destroy(sandbox)  # idempotent


def test_a_check_box_gets_the_patch_and_answers_with_the_checks_results(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    test, lint = Check("test", "pytest"), Check("lint", "ruff check")
    outcome = Outcome("run-1", runner_uid=10001)
    outcome.finish("succeeded", 0, "", 9)
    outcome.checks = (test, lint)
    outcome.check_results = (
        CheckResult(test, CheckStatus.FAILED, exit_code=1, duration_ms=5, output="no\n"),
        CheckResult(lint, CheckStatus.TIMED_OUT, omitted_bytes=3, error="stopped"),
    )
    microvm = backend(FakeApi(ended_pod, f"{result_line(outcome.document())}\n"))

    sandbox = microvm.start(dataclasses.replace(request_, patch=b"the agent's patch"))
    placed = storage / sandbox / "agent.patch"
    assert placed.read_bytes() == b"the agent's patch"
    # For the run pods' group, and for nobody else.
    assert placed.stat().st_mode & 0o777 == 0o640
    microvm.exec(sandbox)
    outputs = microvm.collect(sandbox)
    microvm.destroy(sandbox)

    assert outputs.checks == (test, lint)
    assert outputs.check_results == outcome.check_results
    assert not list(storage.iterdir())


def forwarder_request(status: int, **fields: object) -> str:
    line = {"event": "request", "method": "POST", "path": "/v1/messages", "status": status}
    return json.dumps({**line, "upstream": "pii-service", "run_id": "run-1", **fields})


def test_the_pii_service_counts_in_the_forwarders_log_become_the_runs_pii_counts(
    backend: MakeBackend, request_: RunRequest
) -> None:
    # Two model requests the PII service scanned (5 and 2 values); one it refused (no
    # count), one the forwarder refused itself, and lines that are not the forwarder's
    # request lines. Counts that are not a non-negative integer are not counts.
    log = "\n".join(
        [
            '{"event":"listening"}',
            forwarder_request(200, pii_detections=5),
            forwarder_request(401),
            forwarder_request(200, pii_detections=2),
            forwarder_request(429, pii_detections=-1),
            forwarder_request(200, pii_detections=True),
            forwarder_request(200, pii_detections="3"),
            json.dumps({"event": "refused", "pii_detections": 9}),
            "not json",
            "",
        ]
    )
    api = FakeApi(ended_pod, succeeded_log("run-1"), forwarder_log=log)
    microvm = backend(api)
    sandbox = microvm.start(request_)

    microvm.exec(sandbox)

    assert microvm.collect(sandbox).pii == PiiCounts(model_requests=2, detections=7)
    microvm.destroy(sandbox)


def test_a_run_without_scanned_model_requests_has_no_pii_counts(
    backend: MakeBackend, request_: RunRequest
) -> None:
    api = FakeApi(ended_pod, succeeded_log("run-1"), forwarder_log=forwarder_request(401) + "\n")
    microvm = backend(api)
    sandbox = microvm.start(request_)

    microvm.exec(sandbox)

    assert microvm.collect(sandbox).pii is None
    microvm.destroy(sandbox)


def test_a_failed_input_leaves_no_job_and_no_workspace(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    api = FakeApi(ended_pod, "", refuse_config_maps=True)
    microvm = backend(api)

    with pytest.raises(BackendError, match="did not take the run's input"):
        microvm.start(request_)

    assert microvm.live() == frozenset()
    assert not api.jobs
    assert not api.pods
    assert not list(storage.iterdir())


def test_an_unknown_base_commit_creates_nothing(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    api = FakeApi(ended_pod, "")
    missing = RunRequest(
        run_id="run-1",
        agent=AGENT,
        workspace_repository=request_.workspace_repository,
        base_commit="0" * 40,
        task="true",
    )

    with pytest.raises(BackendError):
        backend(api).start(missing)

    assert api.calls == []
    assert not list(storage.iterdir())


def handed_over(request: RunRequest, bundle: Path) -> RunRequest:
    """The same run, on a repository that the caller hands over."""
    assert request.workspace_repository is not None
    repository = Path(urllib.parse.urlparse(request.workspace_repository).path)
    bundle_start_commit(repository / ".git" / "objects", request.base_commit, bundle)
    return dataclasses.replace(request, workspace_repository=None, workspace_bundle=bundle)


def test_a_handed_over_bundle_is_in_the_storage_once_and_stays_its_callers(
    backend: MakeBackend, storage: Path, request_: RunRequest, tmp_path: Path
) -> None:
    bundle = tmp_path / "handed-over.bundle"
    microvm = backend(FakeApi(running_pod, ""))

    sandbox = microvm.start(handed_over(request_, bundle))

    placed = storage / sandbox / "workspace.bundle"
    assert bundle_commit(placed) == request_.base_commit
    assert placed.samefile(bundle)
    microvm.destroy(sandbox)
    # The run's check box starts from it too.
    assert bundle_commit(bundle) == request_.base_commit


def test_a_workspace_above_the_limit_creates_nothing(
    backend: MakeBackend, storage: Path, request_: RunRequest, tmp_path: Path
) -> None:
    request = handed_over(request_, tmp_path / "handed-over.bundle")
    assert request.workspace_bundle is not None
    limit = 100 * 1024 * 1024
    os.truncate(request.workspace_bundle, limit + 1)
    api = FakeApi(ended_pod, "")

    with pytest.raises(BackendError, match=rf"{limit + 1} bytes.*limit is {limit} bytes"):
        backend(api).start(request)

    assert api.calls == []
    assert not list(storage.iterdir())


def test_the_workspace_goes_although_the_api_server_cannot_be_reached(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    class Gone(FakeApi):
        gone = False

        def call(self, *args: Any, **kwargs: Any) -> Answer:
            if self.gone:
                raise KubernetesError("the API server cannot be reached")
            return super().call(*args, **kwargs)

    api = Gone(running_pod, "")
    microvm = backend(api)
    sandbox = microvm.start(request_)
    api.gone = True

    with pytest.raises(BackendError):
        microvm.destroy(sandbox)

    assert not list(storage.iterdir())


def test_without_kvm_on_any_node_the_run_fails_instead_of_waiting(
    backend: MakeBackend, request_: RunRequest
) -> None:
    api = FakeApi(unschedulable_pod, "")
    microvm = backend(api, unschedulable_timeout_s=0.1)
    sandbox = microvm.start(request_)

    with pytest.raises(BackendError, match=r"devic\.es/kvm"):
        microvm.exec(sandbox)

    microvm.destroy(sandbox)
    assert microvm.live() == frozenset()


def test_a_pod_without_a_result_is_an_error_naming_why(
    backend: MakeBackend, request_: RunRequest
) -> None:
    def gate_failed(name: str) -> dict[str, Any]:
        terminated = {"exitCode": 1, "message": "the pod's NetworkPolicy is not enforced"}
        return {
            "status": {
                "phase": "Failed",
                "initContainerStatuses": [{"name": "gate", "state": {"terminated": terminated}}],
            }
        }

    api = FakeApi(gate_failed, "")
    microvm = backend(api)
    sandbox = microvm.start(request_)

    with pytest.raises(BackendError, match="NetworkPolicy is not enforced"):
        microvm.exec(sandbox)

    microvm.destroy(sandbox)


def test_destroy_during_exec_ends_it(backend: MakeBackend, request_: RunRequest) -> None:
    api = FakeApi(running_pod, "")
    microvm = backend(api)
    sandbox = microvm.start(request_)
    threading.Timer(0.2, microvm.destroy, args=(sandbox,)).start()
    started = time.monotonic()

    with pytest.raises(SandboxGoneError):
        microvm.exec(sandbox)

    assert time.monotonic() - started < 5
    time.sleep(0.1)
    assert microvm.live() == frozenset()


def test_stop_tells_the_runner_and_takes_what_it_reports(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    api = FakeApi(running_pod, "")
    microvm = backend(api)
    sandbox = microvm.start(request_)
    outcome = Outcome("run-1", runner_uid=10001)
    outcome.finish("internal_error", 1, "stopped", 9)

    def runner() -> None:
        until = time.monotonic() + 5
        while not (storage / sandbox / "stop").exists() and time.monotonic() < until:
            time.sleep(0.01)
        api.microbox_log = result_line(outcome.document())
        api.pods[f"{sandbox}-pod"].update(ended_pod(sandbox))

    threading.Thread(target=runner).start()
    threading.Timer(0.2, microvm.stop, args=(sandbox,)).start()

    microvm.exec(sandbox)
    outputs = microvm.collect(sandbox)
    microvm.destroy(sandbox)

    assert (outputs.summary.status, outputs.patch) == (RunStatus.INTERNAL_ERROR, b"")
    assert b"run_finished" in outputs.events
    assert not list(storage.iterdir())


def test_a_sandbox_whose_runner_has_not_begun_cannot_be_stopped(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    microvm = backend(FakeApi(unschedulable_pod, ""))
    sandbox = microvm.start(request_)

    with pytest.raises(BackendError, match="has not begun"):
        microvm.stop(sandbox)

    microvm.destroy(sandbox)
    with pytest.raises(SandboxGoneError):
        microvm.stop(sandbox)
    assert not list(storage.iterdir())


def test_live_lists_only_this_owners_sandboxes(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    api = FakeApi(running_pod, "")
    ours = backend(api)
    theirs = MicroVMBackend(
        api=api,
        handover=HandoverDirectory(storage),
        config=CONFIG.with_owner("amp-t2-test"),
        wall_clock_limit_s=60,
        poll_interval_s=0.01,
    )

    mine = ours.start(request_)
    other = theirs.start(request_)

    assert ours.live() == {mine}
    assert theirs.live() == {other}
    assert api.jobs[other]["metadata"]["labels"][LABEL_SANDBOX] == other
    ours.destroy(mine)
    theirs.destroy(other)


# --- the package fetch (ADR-0020) -----------------------------------------------------------


@pytest.fixture
def registry(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Registry]:
    with Registry(tmp_path_factory.mktemp("registry")).serving() as registry:
        registry.answers[INICONFIG_URL] = File(STAND_INS["iniconfig"])
        yield registry


class FetchingApi(FakeApi):
    """Its pod of a fetch does what the real one does, in the directories the Job mounts."""

    def __init__(self, storage: Path, registry: Registry) -> None:
        super().__init__(self.fetch, succeeded_log("run-1"))
        self.storage = storage
        self.registry = registry
        self.fetches: list[str] = []

    def fetch(self, name: str) -> dict[str, Any]:
        if not name.startswith("pkg-"):
            return ended_pod(name)
        self.fetches.append(name)
        spec = self.jobs[name]["spec"]["template"]["spec"]
        lockfiles, packages, cache = (
            self.storage / mount["subPath"] for mount in spec["containers"][0]["volumeMounts"]
        )
        # The kubelet would make a missing one, and it would be root's.
        assert cache.is_dir()
        # The pod's group may write there, and only there.
        assert packages.stat().st_mode & 0o070 == 0o070
        assert lockfiles.stat().st_mode & 0o027 == 0
        self.forwarder_log = result_line(
            run_fetch(lockfiles, packages, self.registry.downloads(), cache)
        )
        return {
            "status": {
                "containerStatuses": [{"name": "fetch", "state": {"terminated": {"exitCode": 0}}}]
            }
        }


def with_lockfile(request: RunRequest, sha256: str) -> RunRequest:
    """The request, for a commit whose config names a ``uv.lock`` with iniconfig."""
    assert request.workspace_repository is not None
    repo = Path(request.workspace_repository.removeprefix("file://"))
    for path, content in {**python_project(sha256), ".amp.toml": config("python")}.items():
        (repo / path).write_text(content)
    return dataclasses.replace(request, base_commit=commit_all(repo, "lockfile"))


def test_the_packages_are_fetched_by_a_pod_of_their_own_and_stay_until_they_are_removed(
    backend: MakeBackend, storage: Path, registry: Registry, request_: RunRequest
) -> None:
    api = FetchingApi(storage, registry)
    microvm = backend(api)

    packages = microvm.fetch_packages(with_lockfile(request_, sha256(STAND_INS["iniconfig"])))

    assert packages is not None
    assert api.fetches == [packages]
    [fetched] = (storage / packages / "packages").iterdir()
    assert hashlib.sha256(fetched.read_bytes()).hexdigest() == sha256(STAND_INS["iniconfig"])
    # The pod had the lockfile and which toolchain it is for: no source, no task.
    sent = {file.name: file.read_text() for file in (storage / packages / "lockfiles").iterdir()}
    assert set(sent) == {"0", "fetch.json"}
    assert json.loads(sent["fetch.json"]) == {
        "lockfiles": ["uv.lock"],
        "toolchains": {"python": "3.13.18"},
    }
    # The pod is gone, and so are the objects of the start commit.
    assert not api.jobs
    assert not api.pods
    assert runs_leftovers(storage) == [packages]

    microvm.remove_packages(packages)

    assert not runs_leftovers(storage)
    microvm.remove_packages(packages)  # idempotent


def runs_leftovers(storage: Path) -> list[str]:
    """What is in the storage besides the package cache, which outlives the runs."""
    return [path.name for path in storage.iterdir() if path.name != "package-cache"]


def test_a_second_run_takes_its_packages_from_the_cache_and_checks_them_again(
    backend: MakeBackend, storage: Path, registry: Registry, request_: RunRequest
) -> None:
    wheel = STAND_INS["iniconfig"]
    microvm = backend(FetchingApi(storage, registry))
    request = with_lockfile(request_, sha256(wheel))

    def run() -> bytes:
        packages = microvm.fetch_packages(request)
        assert packages is not None
        [fetched] = (storage / packages / "packages").iterdir()
        content = fetched.read_bytes()
        microvm.remove_packages(packages)
        return content

    assert run() == wheel
    assert run() == wheel
    assert registry.requests == [INICONFIG_URL]

    [entry] = (storage / "package-cache").iterdir()
    entry.write_bytes(b"another package")
    assert run() == wheel
    assert registry.requests == [INICONFIG_URL] * 2
    assert entry.read_bytes() == wheel
    assert run() == wheel
    assert registry.requests == [INICONFIG_URL] * 2


def test_a_package_with_another_hash_refuses_the_run_and_leaves_nothing(
    backend: MakeBackend, storage: Path, registry: Registry, request_: RunRequest
) -> None:
    api = FetchingApi(storage, registry)

    with pytest.raises(RunRefusedError, match=r"iniconfig 2\.3\.1 .* hash") as refused:
        backend(api).fetch_packages(with_lockfile(request_, "0" * 64))

    assert refused.value.status is RunStatus.PACKAGES_REJECTED
    assert not api.jobs
    assert not runs_leftovers(storage)


@pytest.mark.parametrize(
    "written",
    [
        None,
        "[toolchains]\n",
        "lockfiles = 1",
        # The start commit has no such file.
        'lockfiles = ["uv.lock"]\n[toolchains]\npython = "3.13.18"\n',
    ],
)
def test_without_a_lockfile_there_is_no_fetch_and_a_bad_config_is_left_to_the_run(
    backend: MakeBackend,
    storage: Path,
    registry: Registry,
    request_: RunRequest,
    written: str | None,
) -> None:
    api = FetchingApi(storage, registry)
    if written is not None:
        assert request_.workspace_repository is not None
        repo = Path(request_.workspace_repository.removeprefix("file://"))
        (repo / ".amp.toml").write_text(written)
        request_ = dataclasses.replace(request_, base_commit=commit_all(repo, "config"))

    assert backend(api).fetch_packages(request_) is None

    assert api.calls == []
    assert not runs_leftovers(storage)


def test_a_repository_with_large_similar_files_is_not_refused_by_the_fetch(
    backend: MakeBackend, storage: Path, registry: Registry, request_: RunRequest
) -> None:
    assert request_.workspace_repository is not None
    repo = Path(request_.workspace_repository.removeprefix("file://"))
    commit = commit_large_similar_files(repo)

    # Its run does not need a fetch: the run pod, which has the memory, unpacks it as ever.
    request = dataclasses.replace(request_, base_commit=commit)
    assert backend(FetchingApi(storage, registry)).fetch_packages(request) is None

    assert not runs_leftovers(storage)


def test_a_fetch_without_a_result_is_an_error_and_leaves_nothing(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    def killed(name: str) -> dict[str, Any]:
        state = {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}
        return {"status": {"containerStatuses": [{"name": "fetch", "state": state}]}}

    api = FakeApi(killed, "", forwarder_log="no result")

    with pytest.raises(BackendError, match="OOMKilled"):
        backend(api).fetch_packages(with_lockfile(request_, "0" * 64))

    assert not api.jobs
    assert not runs_leftovers(storage)


def test_a_fetch_that_was_taken_over_cannot_fill_the_services_memory_with_its_log(
    backend: MakeBackend, storage: Path, request_: RunRequest
) -> None:
    def ended(name: str) -> dict[str, Any]:
        state = {"terminated": {"exitCode": 0}}
        return {"status": {"containerStatuses": [{"name": "fetch", "state": state}]}}

    noise = "noise\n" * 1_000_000
    result = result_line({"uid": 10001, "error": None, "packages": 1})
    request = with_lockfile(request_, "0" * 64)

    api = FakeApi(ended, "", forwarder_log=noise + result)
    assert backend(api).fetch_packages(request) is not None
    assert api.largest_log <= 128 * 1024

    api = FakeApi(ended, "", forwarder_log="x" * 5_000_000)
    with pytest.raises(BackendError, match="without a result"):
        backend(api).fetch_packages(request)
    assert api.largest_log <= 128 * 1024


@pytest.mark.parametrize("state", ["running", "waiting"])
def test_a_stopped_run_ends_its_fetch_and_leaves_nothing(
    backend: MakeBackend, storage: Path, request_: RunRequest, state: str
) -> None:
    # A fetch waits while its image is loaded and its policy gate works.
    def fetching(name: str) -> dict[str, Any]:
        return {"status": {"containerStatuses": [{"name": "fetch", "state": {state: {}}}]}}

    api = FakeApi(fetching, "")
    microvm = backend(api)
    request = with_lockfile(request_, "0" * 64)
    seen: list[object] = []

    def stop() -> None:
        while not api.jobs:
            time.sleep(0.01)
        # `amp kill` finds it like a sandbox.
        seen.extend(microvm.live())
        request.stopped.set()

    stopping = threading.Thread(target=stop)
    stopping.start()
    with pytest.raises(SandboxGoneError):
        microvm.fetch_packages(request)
    stopping.join()

    assert len(seen) == 1
    assert not api.jobs
    assert not api.pods
    assert not runs_leftovers(storage)
