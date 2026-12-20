"""The microVM backend's protocol with the API server (T1), against an in-memory API.

The fake API keeps Jobs, ConfigMaps and pods as the API server would and, when a Job is
created, gives it a pod whose ``microbox`` container ends with a log the test chooses.
It checks what the backend sends (paths, objects, label selectors) and what it makes of
the answers. That Kubernetes runs the pod as asked is T2's (``t2_microvm_backend.py``).
"""

import json
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    PiiCounts,
    RunRequest,
    RunStatus,
    SandboxGoneError,
)
from amp_sandbox.kubernetes import Answer, KubernetesApi
from amp_sandbox.microvm import (
    LABEL_OWNER,
    LABEL_SANDBOX,
    MicroVMBackend,
    MicroVMConfig,
    input_name,
)
from amp_sandbox.microvm_runner import Outcome, result_line
from amp_sandbox.testing.contract import git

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
            return Answer(
                200,
                (self.microbox_log if container == "microbox" else self.forwarder_log).encode(),
            )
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


def backend(api: FakeApi, **kwargs: float) -> MicroVMBackend:
    return MicroVMBackend(
        api=api, config=CONFIG, wall_clock_limit_s=60, poll_interval_s=0.01, **kwargs
    )


def test_a_run_goes_through_a_job_its_input_and_the_runners_result(request_: RunRequest) -> None:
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
    assert config_map["binaryData"]["workspace.bundle"]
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
    with pytest.raises(SandboxGoneError):
        microvm.collect(sandbox)
    microvm.destroy(sandbox)  # idempotent


def forwarder_request(status: int, **fields: object) -> str:
    line = {"event": "request", "method": "POST", "path": "/v1/messages", "status": status}
    return json.dumps({**line, "upstream": "pii-service", "run_id": "run-1", **fields})


def test_the_pii_service_counts_in_the_forwarders_log_become_the_runs_pii_counts(
    request_: RunRequest,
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


def test_a_run_without_scanned_model_requests_has_no_pii_counts(request_: RunRequest) -> None:
    api = FakeApi(ended_pod, succeeded_log("run-1"), forwarder_log=forwarder_request(401) + "\n")
    microvm = backend(api)
    sandbox = microvm.start(request_)

    microvm.exec(sandbox)

    assert microvm.collect(sandbox).pii is None
    microvm.destroy(sandbox)


def test_a_failed_input_leaves_no_job(request_: RunRequest) -> None:
    api = FakeApi(ended_pod, "", refuse_config_maps=True)
    microvm = backend(api)

    with pytest.raises(BackendError, match="did not take the run's input"):
        microvm.start(request_)

    assert microvm.live() == frozenset()
    assert not api.jobs
    assert not api.pods


def test_an_unknown_base_commit_creates_nothing(request_: RunRequest) -> None:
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


def test_without_kvm_on_any_node_the_run_fails_instead_of_waiting(request_: RunRequest) -> None:
    api = FakeApi(unschedulable_pod, "")
    microvm = backend(api, unschedulable_timeout_s=0.1)
    sandbox = microvm.start(request_)

    with pytest.raises(BackendError, match=r"devic\.es/kvm"):
        microvm.exec(sandbox)

    microvm.destroy(sandbox)
    assert microvm.live() == frozenset()


def test_a_pod_without_a_result_is_an_error_naming_why(request_: RunRequest) -> None:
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


def test_destroy_during_exec_ends_it(request_: RunRequest) -> None:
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


def test_live_lists_only_this_owners_sandboxes(request_: RunRequest) -> None:
    api = FakeApi(running_pod, "")
    ours = backend(api)
    theirs = MicroVMBackend(
        api=api,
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
