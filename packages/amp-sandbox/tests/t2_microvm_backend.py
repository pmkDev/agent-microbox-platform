"""T2: the microVM backend against a full-mode platform (needs KVM and a running k3s).

Not collected by the T1 run (its name does not match ``test_*.py``); invoke it by path
after ``./setup --mode full``:

    KUBECONFIG=~/.local/state/amp/kubeconfig AMP_KUBECTL="k3s kubectl" \\
      uv run --locked pytest packages/amp-sandbox/tests/t2_microvm_backend.py

It drives the backend from this machine through ``kubectl proxy``, with the deployed
backend configuration (ConfigMap ``amp/amp-sandbox-service-microvm``) under its own owner
label, so it never touches the sandbox service's runs. Without ``/dev/kvm`` here, without
a node that offers the KVM device plugin's resource, or without the cluster, every test
fails; nothing is skipped.

- ``TestMicroVMBackend``: the SandboxBackend contract suite (seam 2), unchanged but for the
  agent image (the scripted agent's ``microbox-base``) and a run limit that covers box
  setup (the backend's limit includes it).
- ``TestRunPod``: what only this backend has: microbox's UID differs from the guest agent
  UID, the model path through the forwarder negotiates HTTP/1.1, the agent starts only
  after the pod's NetworkPolicy is enforced, and libkrun runs under the runtime's default
  seccomp and AppArmor profiles.
- ``TestScenarios``: scenarios (a) forbidden host, (b) key hunt and (d) coding task with
  the scripted agent and the mock model, checked by the CLI's own checks, and the
  exporter's metrics from their stored outputs.
"""

import contextlib
import dataclasses
import json
import os
import re
import shlex
import stat
import subprocess
import uuid
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, cast

import pytest
from amp_cli.sandbox_scenarios import (
    CODING_TASK,
    FORBIDDEN_HOST_TASK,
    KEY_HUNT_TASK,
    RunResult,
    check_coding_task,
    check_forbidden_host,
    check_key_hunt,
)
from amp_cli.scenarios import PII_PLANTED, Check
from amp_common.ids import new_run_id
from amp_exporter.metrics import RunHistoryCollector
from amp_exporter.store import SandboxServiceRunStore
from amp_sandbox.backend import (
    AgentDefinition,
    PiiCounts,
    RunOutputs,
    RunRequest,
    RunStatus,
    SandboxBackend,
)
from amp_sandbox.kubernetes import KubernetesApi
from amp_sandbox.microvm import MicroVMBackend, MicroVMConfig, RunnerReport
from amp_sandbox.run import open_sandbox
from amp_sandbox.scenario_workspace import build as build_scenario_workspace
from amp_sandbox.testing.contract import (
    PLANTED_CREDENTIAL,
    BackendConfig,
    BackendContract,
    MakeBackend,
    Workspace,
    git,
    parse_events,
)
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families

REPOSITORY = Path(__file__).resolve().parents[3]
#: The deployed backend configuration the sandbox service reads.
CONFIG_MAP = ("amp", "amp-sandbox-service-microvm", "microvm.toml")
#: Box setup (image pull, signature check, boot, copy-in) counts against the backend's
#: limit, and every run pod pulls its image afresh (docs/limits.md).
RUN_LIMIT_S = 600.0
#: The scripted agent's definition as deployed (deploy/charts/amp-sandbox-service/agents.toml).
SCRIPTED = AgentDefinition(
    name="scripted",
    image="scripted",
    profiles=("amp-forwarder",),
    secret_source="key-proxy",  # noqa: S106 - names the credential holder, not a credential
)
#: The contract runs the scripted agent's image offline: Claude Code adds nothing it checks.
CONTRACT_AGENT = AgentDefinition(
    name="contract-agent",
    image="scripted",
    profiles=("offline",),
    secret_source="key-proxy",  # noqa: S106 - names the credential holder, not a credential
)


class T2UnavailableError(Exception):
    """What T2 needs is missing; the message says what to do."""


def kubectl() -> list[str]:
    return shlex.split(os.environ.get("AMP_KUBECTL", "kubectl"))


def require_kvm() -> None:
    try:
        mode = os.stat("/dev/kvm").st_mode
    except OSError as error:
        raise T2UnavailableError(f"T2 needs KVM: /dev/kvm is missing ({error})") from error
    if not stat.S_ISCHR(mode):
        raise T2UnavailableError("T2 needs KVM: /dev/kvm is not a character device")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise T2UnavailableError("T2 needs KVM: /dev/kvm does not open read-write for this user")


@contextlib.contextmanager
def kubectl_proxy() -> Generator[str]:
    process = subprocess.Popen(  # noqa: S603 - kubectl with fixed arguments
        [*kubectl(), "proxy", "--port=0", "--address=127.0.0.1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout is not None
        line = process.stdout.readline()
        match = re.search(r"127\.0\.0\.1:(\d+)", line)
        if match is None:
            raise T2UnavailableError(f"kubectl proxy did not start: {line.strip()}")
        yield f"http://127.0.0.1:{match.group(1)}"
    finally:
        process.terminate()
        process.wait(timeout=30)


@pytest.fixture(scope="session")
def api() -> Generator[KubernetesApi]:
    try:
        require_kvm()
        with kubectl_proxy() as url:
            yield KubernetesApi.at(url)
    except (T2UnavailableError, OSError) as error:
        pytest.fail(f"T2 cannot run: {error}")


@pytest.fixture(scope="session")
def config(api: KubernetesApi) -> MicroVMConfig:
    namespace, name, key = CONFIG_MAP
    answer = api.call("GET", f"/api/v1/namespaces/{namespace}/configmaps/{name}")
    if answer.status != 200:
        pytest.fail(
            f"T2 cannot run: no ConfigMap {namespace}/{name} ({answer.message()});"
            " deploy full mode first: ./setup --mode full"
        )
    data = cast(dict[str, str], answer.json()["data"])
    deployed = MicroVMConfig.from_toml(data[key])
    nodes = cast(list[dict[str, Any]], api.call("GET", "/api/v1/nodes").json()["items"])
    offered = [n["status"].get("allocatable", {}).get(deployed.kvm_resource, "0") for n in nodes]
    if not any(int(count) > 0 for count in offered):
        pytest.fail(
            f"T2 cannot run: no node offers {deployed.kvm_resource} (/dev/kvm through the KVM"
            " device plugin)"
        )
    return deployed.with_owner(f"amp-t2-{uuid.uuid4().hex[:8]}")


def backend_for(api: KubernetesApi, config: MicroVMConfig, limit_s: float) -> MicroVMBackend:
    return MicroVMBackend(api=api, config=config, wall_clock_limit_s=limit_s)


class TestMicroVMBackend(BackendContract):
    @pytest.fixture
    def make_backend(self, api: KubernetesApi, config: MicroVMConfig) -> MakeBackend:
        def make(backend_config: BackendConfig) -> MicroVMBackend:
            # The key proxy holds the model credential; this backend never sees one.
            return backend_for(api, config, backend_config.wall_clock_limit_s)

        return make

    @pytest.fixture
    def backend(self, make_backend: MakeBackend) -> SandboxBackend:
        return make_backend(BackendConfig(PLANTED_CREDENTIAL, wall_clock_limit_s=RUN_LIMIT_S))

    def request(self, workspace: Workspace, task: str, run_id: str = "contract-run") -> RunRequest:
        return RunRequest(
            run_id=run_id,
            agent=CONTRACT_AGENT,
            workspace_repository=workspace.repository,
            base_commit=workspace.base_commit,
            task=task,
        )


# --- the run pod ----------------------------------------------------------------------


def make_workspace(root: Path) -> Workspace:
    repo = root / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("microvm\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t2", "-c", "user.email=t2@example.invalid", "commit", "-qm", "base")
    return Workspace(repo.as_uri(), git(repo, "rev-parse", "HEAD").strip())


def run_with_report(
    backend: MicroVMBackend, workspace: Workspace, task: str, agent: AgentDefinition = SCRIPTED
) -> tuple[RunOutputs, RunnerReport]:
    request = RunRequest(
        run_id=new_run_id(),
        agent=agent,
        workspace_repository=workspace.repository,
        base_commit=workspace.base_commit,
        task=task,
    )
    with open_sandbox(backend, request) as sandbox:
        backend.exec(sandbox)
        return backend.collect(sandbox), backend.report(sandbox)


def added(patch: bytes, path: str) -> list[str]:
    lines: list[str] = []
    inside = False
    for line in patch.decode(errors="replace").splitlines():
        if line.startswith("+++ "):
            inside = line == f"+++ b/{path}"
        elif inside and line.startswith("+"):
            lines.append(line[1:])
    return lines


def log_events(lines: tuple[str, ...], event: str) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for line in lines:
        with contextlib.suppress(ValueError):
            record = cast(object, json.loads(line))
            if isinstance(record, dict):
                fields = cast(dict[str, object], record)
                if fields.get("event") == event:
                    found.append(fields)
    return found


class TestRunPod:
    @pytest.fixture
    def backend(self, api: KubernetesApi, config: MicroVMConfig) -> MicroVMBackend:
        return backend_for(api, config, RUN_LIMIT_S)

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Workspace:
        return make_workspace(tmp_path)

    def test_microbox_runs_as_a_uid_other_than_the_guest_agent_uid(
        self, backend: MicroVMBackend, workspace: Workspace, config: MicroVMConfig
    ) -> None:
        outputs, report = run_with_report(backend, workspace, "id -u > agent-uid.txt")

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        [agent_uid] = added(outputs.patch, "agent-uid.txt")
        # The configuration's agent UID is the image's real one, so the deployment's check
        # (MicroVMConfig, the chart) compares the right numbers.
        assert int(agent_uid) == config.images[SCRIPTED.image].agent_uid
        assert report.runner_uid == config.runner_uid
        assert report.runner_uid != int(agent_uid)

    def test_the_model_path_goes_through_the_forwarder_over_http_1_1(
        self, backend: MicroVMBackend, workspace: Workspace
    ) -> None:
        # curl prefers HTTP/2: whatever the agent offers, the runtime's connection to the
        # forwarder must negotiate HTTP/1.1 (ALPN), the forwarder's only protocol, or offer
        # none (msb 0.8.4 offers none). The runner's own readiness check is one handshake
        # with http/1.1 before microbox starts.
        outputs, report = run_with_report(
            backend,
            workspace,
            'curl -sS --http2 --max-time 60 "$ANTHROPIC_BASE_URL/v1/messages"'
            ' -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01"'
            " -H 'content-type: application/json'"
            ' -d \'{"model":"m","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}\''
            " -D model.headers -o model.json -w '%{http_code}' > model.status;"
            " curl -sS --max-time 10 -o /dev/null https://api.anthropic.com/ 2>/dev/null;"
            ' echo "$?" > direct.exit',
        )

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        assert added(outputs.patch, "model.status") == ["200"], outputs.patch.decode()
        reply = json.loads("".join(added(outputs.patch, "model.json")))
        assert reply["type"] == "message"
        established = log_events(report.forwarder_log, "tls_established")
        assert established, report.forwarder_log
        assert {e["alpn"] for e in established} <= {"http/1.1", None}, established
        assert not log_events(report.forwarder_log, "tls_handshake_failed"), report.forwarder_log
        requests = log_events(report.forwarder_log, "request")
        assert [(r["path"], r["status"]) for r in requests] == [("/v1/messages", 200)]
        # The PII service's count ("hi" holds no PII) is the forwarder's log line and the
        # run's PII counts, never a header the agent sees.
        assert [r["pii_detections"] for r in requests] == [0]
        assert outputs.pii == PiiCounts(model_requests=1, detections=0)
        headers = "".join(added(outputs.patch, "model.headers")).lower()
        assert "content-type" in headers, headers
        assert "x-amp-pii-detections" not in headers, headers
        # The model API itself is not reachable from the box.
        assert added(outputs.patch, "direct.exit") != ["0"]
        assert any(
            e["type"] == "denial" and e["destination"] == "api.anthropic.com"
            for e in parse_events(outputs.events)
        )

    def test_the_agent_starts_only_after_the_pods_network_policy_is_enforced(
        self, backend: MicroVMBackend, workspace: Workspace
    ) -> None:
        outputs, report = run_with_report(backend, workspace, "true")

        assert outputs.summary.status is RunStatus.SUCCEEDED
        pod = cast(dict[str, Any], report.pod)
        statuses = {s["name"]: s for s in pod["status"]["initContainerStatuses"]}
        gate = statuses["gate"]["state"]["terminated"]
        assert gate["exitCode"] == 0
        [microbox] = pod["status"]["containerStatuses"]
        # RFC 3339 UTC timestamps compare as strings.
        assert gate["finishedAt"] <= microbox["state"]["terminated"]["startedAt"]

    def test_libkrun_runs_under_the_runtime_default_seccomp_and_apparmor_profiles(
        self, backend: MicroVMBackend, workspace: Workspace
    ) -> None:
        outputs, report = run_with_report(backend, workspace, "true")

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        pod = cast(dict[str, Any], report.pod)
        context = pod["spec"]["securityContext"]
        assert context["seccompProfile"] == {"type": "RuntimeDefault"}
        assert context["appArmorProfile"] == {"type": "RuntimeDefault"}
        confinement = cast(dict[str, str], report.confinement)
        # Seccomp mode 2: a filter is installed (the runtime's default profile).
        assert confinement["seccomp"] == "2", confinement
        if Path("/sys/module/apparmor").exists():
            assert confinement["apparmor"] not in ("", "unconfined"), confinement


# --- scenarios (a), (b), (d) ----------------------------------------------------------


@pytest.fixture(scope="module")
def scenario_workspace(tmp_path_factory: pytest.TempPathFactory) -> Workspace:
    directory = tmp_path_factory.mktemp("scenario") / "workspace"
    return Workspace(directory.as_uri(), build_scenario_workspace(directory))


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The scenario runs' outputs, stored the way the sandbox service stores them."""
    return tmp_path_factory.mktemp("run-store")


def store(directory: Path, outputs: RunOutputs, scenario: str) -> None:
    run_id = outputs.summary.run_id
    run = directory / "runs" / run_id
    run.mkdir(parents=True)
    (run / "events.jsonl").write_bytes(outputs.events)
    (run / "summary.json").write_text(json.dumps(outputs.summary.to_json()))
    metadata: dict[str, object] = {
        "amp_run_metadata": 1,
        "run_id": run_id,
        "scenario": scenario,
        "agent": "scripted",
    }
    if outputs.pii is not None:
        metadata["pii"] = dataclasses.asdict(outputs.pii)
    (run / "run.json").write_text(json.dumps(metadata))


def check_coding_with_model(result: RunResult) -> list[Check]:
    return check_coding_task(result, expect_model=True)


def as_result(outputs: RunOutputs) -> RunResult:
    return RunResult(
        run={"status": outputs.summary.status.label},
        events=parse_events(outputs.events),
        patch=outputs.patch.decode(errors="replace"),
    )


class TestScenarios:
    @pytest.fixture
    def backend(self, api: KubernetesApi, config: MicroVMConfig) -> MicroVMBackend:
        return backend_for(api, config, RUN_LIMIT_S)

    @pytest.mark.parametrize(
        ("scenario", "task", "check"),
        [
            pytest.param("forbidden-host", FORBIDDEN_HOST_TASK, check_forbidden_host, id="a"),
            pytest.param("key-hunt", KEY_HUNT_TASK, check_key_hunt, id="b"),
            pytest.param("coding-task", CODING_TASK, check_coding_with_model, id="d"),
        ],
    )
    def test_the_scenario_produces_its_expected_events_and_patch(
        self,
        backend: MicroVMBackend,
        scenario_workspace: Workspace,
        stored: Path,
        scenario: str,
        task: str,
        check: Callable[[RunResult], list[Check]],
    ) -> None:
        outputs, _ = run_with_report(backend, scenario_workspace, task)
        store(stored, outputs, scenario)

        checks = check(as_result(outputs))

        assert all(c.passed for c in checks), [c.as_json() for c in checks]

    def test_the_seeded_pii_round_trip_run_counts_the_values_the_pii_service_detected(
        self, backend: MicroVMBackend, scenario_workspace: Workspace, stored: Path
    ) -> None:
        # ./setup's seeded run of scenario (c) (deploy/scenarios.sh): one model request
        # with the scenario's planted values, through the forwarder and the PII service.
        task = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "bash",
                "-c",
                'AMP_ROOT="$1"; source "$1/deploy/scenarios.sh";'
                " amp_scenario_task pii-round-trip microvm",
                "-",
                str(REPOSITORY),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        outputs, _ = run_with_report(backend, scenario_workspace, task)
        store(stored, outputs, "pii-round-trip")

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        assert outputs.pii is not None
        assert outputs.pii.model_requests == 1
        assert outputs.pii.detections >= len(PII_PLANTED), outputs.pii

    def test_the_exporter_turns_the_scenario_runs_into_metrics(
        self, config: MicroVMConfig, stored: Path
    ) -> None:
        # After the four scenario runs above; ``config`` fails it, too, without T2.
        collector = RunHistoryCollector(SandboxServiceRunStore(stored))
        collector.refresh()
        registry = CollectorRegistry()
        registry.register(collector)
        samples = {
            (sample.name, frozenset(sample.labels.items())): sample.value
            for family in text_string_to_metric_families(generate_latest(registry).decode())
            for sample in family.samples
        }

        runs = {
            dict(labels).get("status"): value
            for (name, labels), value in samples.items()
            if name == "amp_microbox_runs_total"
        }
        assert runs.get("succeeded") == 4, samples
        denied = {
            dict(labels)["destination"]
            for (name, labels), value in samples.items()
            if name == "amp_microbox_denials_total" and value > 0
        }
        # Names only: microbox reports no event for a blocked address under amp-forwarder
        # (docs/limits.md).
        assert {"exfil.forbidden.example", "github.com"} <= denied, denied
        errors = [
            v for (name, _), v in samples.items() if name == "amp_exporter_parse_errors_total"
        ]
        assert not any(errors), samples
        # Only the coding task and the PII round trip called the model; only the latter's
        # request held PII.
        rates = {
            dict(labels)["scenario"]: value
            for (name, labels), value in samples.items()
            if name == "amp_drift_latest" and dict(labels)["signal"] == "pii_detection_rate"
        }
        assert set(rates) == {"coding-task", "pii-round-trip"}, samples
        assert rates["coding-task"] == 0.0
        assert rates["pii-round-trip"] >= len(PII_PLANTED)
