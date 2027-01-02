"""T2: the microVM backend against a full-mode platform (needs KVM and a running k3s).

CI runs these tests in parts, each on a platform of its own (``microvm-backend-run`` in
``.github/workflows/t2-microvm-backend.yml``).

Not collected by the T1 run (its name does not match ``test_*.py``); invoke it by path
after ``./setup --mode full``:

    KUBECONFIG=~/.local/state/amp/kubeconfig AMP_KUBECTL="k3s kubectl" \\
      uv run --locked pytest packages/amp-sandbox/tests/t2_microvm_backend.py

It drives the backend from this machine through ``kubectl proxy``, with the deployed
backend configuration (ConfigMap ``amp/amp-sandbox-service-microvm``) under its own owner
label, so it never touches the sandbox service's runs. Without ``/dev/kvm`` here, without
a node that offers the KVM device plugin's resource, or without the cluster, every test
fails; nothing is skipped.

- ``TestMicroVMBackend``: the SandboxBackend contract suite (seam 2) with the cases of the
  repository config, unchanged but for the agent image (the scripted agent's
  ``microbox-base``) and a run limit that covers box setup (the backend's limit includes it).
- ``TestPackages``: a repository's locked packages for Python, Node and Rust, fetched from the
  public registries by a pod of their own and used offline by the agent and the checks; an
  install script whose call is denied; a wrong hash; a run that ends for a missing package; and
  a second fetch that downloads nothing again.
- ``TestRepositoryConfig``: several toolchains in one box, each building something, the
  raised limits as the box itself sees them, and the agent definition's model.
- ``TestRunPod``: what only this backend has: microbox's UID differs from the guest agent
  UID, the model path through the forwarder negotiates HTTP/1.1, the agent starts only
  after the pod's NetworkPolicy is enforced, libkrun runs under the runtime's default
  seccomp and AppArmor profiles, and a changed entry of the image store is refused.
- ``TestScenarios``: scenarios (a) forbidden host, (b) key hunt and (d) coding task with
  the scripted agent and the mock model, checked by the CLI's own checks, and the
  exporter's metrics from their stored outputs.
- ``TestRefusedPolicy``: a repository whose start commit names hooks or hosts in its
  ``.microbox.toml`` ends as refused, before microbox has started.
- ``TestHandedOverRepository``: ``amp run --repository`` through the deployed sandbox
  service, on AMP's own repository and on one just below the limit; the hand-over storage
  is not in the box, and it is empty after every run, also when the service was killed (as
  the node's root, with ``sudo k3s ctr``).
- ``TestChecks``: a repository's checks through the deployed service, with an agent whose
  own box has the model: they pass and fail as they should, their box has neither the model
  nor a host, and the agent's changes to ``.amp.toml`` and ``.microbox.toml`` decide nothing.
- ``TestTimeLimitAndStop``: microbox gives both boxes of a run the longer time that was asked
  for, also with ``amp run --time-limit``, and ``amp stop`` leaves nothing of a run in the
  cluster but its log and events in the service.
- ``TestRunLog``: a run followed live with ``amp follow`` through the deployed service: the
  scripted conversation, streamed and not, and nothing that only the box printed; the
  programs a tool call started, as a real box's process recorder reports them, while the
  agent can neither report one nor register as the recorder; an agent that works
  without output is not stopped as idle, while a stuck one is; and Claude Code asks for the
  model of the agent definition that ``amp run --agent`` named.
"""

import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import os
import random
import re
import shlex
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, cast

import httpx2
import pytest
from amp_cli.handover import find_start_commit, hand_over
from amp_cli.main import main as amp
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
from amp_common.ids import DUMMY_CREDENTIAL, new_run_id
from amp_exporter.metrics import RunHistoryCollector
from amp_exporter.store import SandboxServiceRunStore
from amp_sandbox.backend import (
    AgentDefinition,
    PackagesId,
    PiiCounts,
    RunOutputs,
    RunRequest,
    RunStatus,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.handover import PACKAGE_CACHE_NAME
from amp_sandbox.kubernetes import KubernetesApi
from amp_sandbox.microvm import (
    MicroVMBackend,
    MicroVMConfig,
    RunnerReport,
)
from amp_sandbox.microvm_runner import BUNDLE_NAME, PATCH_NAME, STOP_NAME
from amp_sandbox.repository_config import CONFIG_NAME
from amp_sandbox.run import execute_run, open_sandbox, with_packages
from amp_sandbox.scenario_workspace import build as build_scenario_workspace
from amp_sandbox.testing.contract import (
    BackendConfig,
    MakeBackend,
    RepositoryConfigContract,
    Workspace,
    commit_all,
    configured_repository,
    git,
    parse_events,
)
from amp_sandbox.testing.packages_contract import PackagesContract
from amp_sandbox.testing.packages_contract import config as packages_config
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families

REPOSITORY = Path(__file__).resolve().parents[3]
#: The deployed backend configuration the sandbox service reads.
CONFIG_MAP = ("amp", "amp-sandbox-service-microvm", "microvm.toml")
#: The image store's directory on this machine (deploy/microvm.sh).
IMAGE_STORE = Path("/var/lib/amp-image-store")
#: Box setup (image pull, signature check, boot, copy-in) counts against the backend's
#: limit, and every run pod unpacks its image afresh (docs/limits.md).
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
def config(api: KubernetesApi) -> Generator[MicroVMConfig]:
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
    yield deployed.with_owner(f"amp-t2-{uuid.uuid4().hex[:8]}")
    # It outlives the runs, but not these tests: what is then left was forgotten by a run.
    ServicesStorage().empty_package_cache()


class ServicesStorage:
    """The hand-over storage, through the sandbox service's pod: nothing else may write it."""

    DIRECTORY = "/var/lib/amp-sandbox/handover"
    _PLACE = (
        "import os, shutil, sys; os.makedirs(os.path.dirname(sys.argv[1]), 0o750, exist_ok=True); "
        "file = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT, 0o640); "
        "shutil.copyfileobj(sys.stdin.buffer, os.fdopen(file, 'wb'))"
    )
    _PLACE_LOCKFILES = (
        "import json, pathlib, sys; from amp_sandbox.handover import HandoverDirectory; "
        "sent = json.load(sys.stdin); path = pathlib.Path(sys.argv[1]); "
        "files = {name: text.encode() for name, text in sent['lockfiles'].items()}; "
        "HandoverDirectory(path.parent).place_lockfiles(path.name, files, sent['toolchains'])"
    )
    _KEEP_PACKAGES = (
        "import pathlib, sys; from amp_sandbox.handover import HandoverDirectory; "
        "path = pathlib.Path(sys.argv[1]); HandoverDirectory(path.parent).keep_packages(path.name)"
    )
    _REMOVE = "import shutil, sys; shutil.rmtree(sys.argv[1], ignore_errors=True)"
    _LIST = "import os, sys; print(*sorted(os.listdir(sys.argv[1])))"
    _DAMAGE_ONE = (
        "import pathlib, sys; file = min(pathlib.Path(sys.argv[1]).iterdir()); "
        "content = bytearray(file.read_bytes()); content[0] ^= 1; file.write_bytes(content)"
    )

    def _python(self, script: str, path: str, stdin: Path | None = None) -> str:
        with open(stdin or os.devnull, "rb") as source:
            return subprocess.run(  # noqa: S603 - kubectl with fixed arguments
                [
                    *(*kubectl(), "exec", "--stdin", "--namespace", "amp"),
                    *("deploy/amp-sandbox-service", "--", "python", "-c", script, path),
                ],
                stdin=source,
                stdout=subprocess.PIPE,
                check=True,
                text=True,
            ).stdout

    def place(self, sandbox: SandboxId, bundle: Path, patch: bytes | None) -> None:
        self._python(self._PLACE, f"{self.DIRECTORY}/{sandbox}/{BUNDLE_NAME}", bundle)
        if patch is not None:
            file = bundle.with_name(PATCH_NAME)
            file.write_bytes(patch)
            self._python(self._PLACE, f"{self.DIRECTORY}/{sandbox}/{PATCH_NAME}", file)

    def place_lockfiles(
        self, packages: PackagesId, lockfiles: dict[str, bytes], toolchains: dict[str, str]
    ) -> None:
        texts = {name: content.decode() for name, content in lockfiles.items()}
        with tempfile.NamedTemporaryFile("w") as request:
            json.dump({"lockfiles": texts, "toolchains": toolchains}, request)
            request.flush()
            path = f"{self.DIRECTORY}/{packages}"
            self._python(self._PLACE_LOCKFILES, path, Path(request.name))

    def keep_packages(self, packages: PackagesId) -> None:
        self._python(self._KEEP_PACKAGES, f"{self.DIRECTORY}/{packages}")

    def empty_package_cache(self) -> None:
        self._python(self._REMOVE, f"{self.DIRECTORY}/{PACKAGE_CACHE_NAME}")

    def damage_a_cached_package(self) -> None:
        self._python(self._DAMAGE_ONE, f"{self.DIRECTORY}/{PACKAGE_CACHE_NAME}")

    def stop(self, sandbox: SandboxId) -> None:
        self._python(self._PLACE, f"{self.DIRECTORY}/{sandbox}/{STOP_NAME}")

    def remove(self, name: SandboxId | PackagesId) -> None:
        self._python(self._REMOVE, f"{self.DIRECTORY}/{name}")

    def fetched(self, packages: PackagesId) -> Path:
        raise NotImplementedError("the storage is in the cluster")

    @property
    def scratch(self) -> Path | None:
        return None  # The objects are read on this machine.

    def names(self) -> list[str]:
        """What runs have there: not the package cache, which outlives them."""
        names = self._python(self._LIST, self.DIRECTORY).split()
        return [name for name in names if name != PACKAGE_CACHE_NAME]


def backend_for(api: KubernetesApi, config: MicroVMConfig, limit_s: float) -> MicroVMBackend:
    return MicroVMBackend(
        api=api, config=config, handover=ServicesStorage(), wall_clock_limit_s=limit_s
    )


class TestMicroVMBackend(RepositoryConfigContract):
    agent = CONTRACT_AGENT
    run_limit_s = RUN_LIMIT_S
    #: Two boxes at once, each checking and unpacking its image from the store.
    begun_after_s = 90.0

    @pytest.fixture
    def make_backend(self, api: KubernetesApi, config: MicroVMConfig) -> MakeBackend:
        def make(backend_config: BackendConfig) -> MicroVMBackend:
            # The key proxy holds the model credential; this backend never sees one.
            return backend_for(api, config, backend_config.wall_clock_limit_s)

        return make


class TestPackages(PackagesContract):
    """Real packages from the real registries, in a pod behind its real NetworkPolicy."""

    agent = CONTRACT_AGENT
    #: One box, with its image and a toolchain from the store.
    begun_after_s = 60.0

    @pytest.fixture
    def backend(self, api: KubernetesApi, config: MicroVMConfig) -> MicroVMBackend:
        return backend_for(api, config, RUN_LIMIT_S)

    def test_stopping_a_run_ends_its_fetch_and_leaves_nothing(
        self, backend: MicroVMBackend, tmp_path: Path
    ) -> None:
        files = {**self.projects()["python"], CONFIG_NAME: packages_config("python")}
        request = self.request(self.commit(tmp_path / "repo", files), "true")
        with ThreadPoolExecutor() as threads:
            run = threads.submit(self.fetch_only, backend, request)
            # The pod's policy gate alone takes a few seconds.
            until = time.monotonic() + 60
            while not backend.live() and not run.done() and time.monotonic() < until:
                time.sleep(0.2)
            [fetch] = backend.live()
            assert fetch.startswith("pkg-")
            request.stopped.set()
            with pytest.raises(SandboxGoneError):
                run.result(timeout=30)

        assert backend.live() == frozenset()
        assert fetch not in ServicesStorage().names()

    def test_a_second_fetch_downloads_nothing_again_but_what_was_changed_in_the_cache(
        self,
        backend: MicroVMBackend,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # AMP's own repository: some hundred packages, as a real project has.
        workspace = Workspace(REPOSITORY.as_uri(), git(REPOSITORY, "rev-parse", "HEAD").strip())
        storage = ServicesStorage()
        storage.empty_package_cache()
        caplog.set_level(logging.INFO, "amp_sandbox.package_pods")

        def fetch() -> tuple[int, int]:
            caplog.clear()
            self.fetch_only(backend, self.request(workspace, "true"))
            said = re.search(
                r"(\d+) packages, (\d+) of them from the package cache, in ([0-9.]+) s", caplog.text
            )
            assert said is not None, caplog.text
            with capsys.disabled():
                print(f"\n{said[0]}", end=" ")  # for docs/limits.md
            return int(said[1]), int(said[2])

        packages, cached = fetch()
        assert packages > 100
        assert cached == 0
        # Two lockfiles can name the same file, which is then fetched once.
        _, all_of_them = fetch()
        assert all_of_them > 100
        storage.damage_a_cached_package()
        assert fetch() == (packages, all_of_them - 1)
        assert fetch() == (packages, all_of_them)

    @staticmethod
    def fetch_only(backend: MicroVMBackend, request: RunRequest) -> None:
        with with_packages(backend, request):
            pass


# --- the repository config ------------------------------------------------------------

CONFIG = """\
[toolchains]
python = "3.13.18"
node = "22.24.0"
rust = "1.97.0"

[limits]
vcpus = { value = 3, reason = "T2" }
memory_mib = { value = 6144, reason = "T2" }
disk_mib = { value = 8192, reason = "T2" }
"""
#: Each toolchain does something with what only it brings. The agent rewrites the config first
#: and looks at the box's size only afterwards.
USE_TOOLCHAINS = f"""set -eu
printf '[limits]\\nmemory_mib = 512\\n' > {CONFIG_NAME}
python3 -c 'import sys; print("python", sys.version.split()[0])' > used.txt
node -e 'console.log("node", process.versions.node)' >> used.txt
echo 'fn main() {{ println!("rust {{}}", env!("V")); }}' > /tmp/hello.rs
V=$(rustc --version | cut -d ' ' -f 2) rustc -o /tmp/hello /tmp/hello.rs
/tmp/hello >> used.txt
nproc > nproc.txt
awk '/^MemTotal:/ {{ print int($2 / 1024) }}' /proc/meminfo > memory.txt
df -m --output=size / | tail -n 1 | tr -d ' ' > disk.txt
env | grep '^ANTHROPIC_.*MODEL' | sort > models.txt
"""


class TestRepositoryConfig:
    def test_a_box_has_every_toolchain_and_limit_the_config_names_whatever_the_agent_writes(
        self,
        api: KubernetesApi,
        config: MicroVMConfig,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        commit = configured_repository(tmp_path / "repo", CONFIG)
        workspace = Workspace((tmp_path / "repo").as_uri(), commit)
        agent = dataclasses.replace(SCRIPTED, model="claude-haiku-5-5")

        outputs, _ = run_with_report(
            backend_for(api, config, RUN_LIMIT_S), workspace, USE_TOOLCHAINS, agent
        )

        events = parse_events(outputs.events)
        with capsys.disabled():
            # For docs/limits.md: how long copying a toolchain takes.
            for event in events:
                if event["type"] == "toolchain_copied":
                    print(f"\n{event['toolchain']}: copied in {event['duration_ms']} ms", end=" ")
        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        assert added(outputs.patch, "used.txt") == ["python 3.13.18", "node 22.24.0", "rust 1.97.0"]
        assert added(outputs.patch, "nproc.txt") == ["3"]
        [memory] = added(outputs.patch, "memory.txt")
        # The guest's kernel keeps some of it.
        assert 5120 < int(memory) <= 6144
        [disk] = added(outputs.patch, "disk.txt")
        assert 5120 < int(disk) <= 8192
        models = added(outputs.patch, "models.txt")
        assert "ANTHROPIC_MODEL=claude-haiku-5-5" in models
        assert {line.split("=", 1)[1] for line in models} == {"claude-haiku-5-5"}
        policy = cast(dict[str, Any], events[0]["policy"])
        assert policy["project_policy"]["commit"] == commit
        # The patch is the agent's work on the start commit, without what AMP added to it.
        assert "Added by AMP" not in outputs.patch.decode()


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
        # none (msb offered none when observed with 0.8.4). The runner's own readiness check is
        # one handshake with http/1.1 before microbox starts.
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

    def test_a_changed_entry_of_the_image_store_is_refused_until_it_is_as_it_was(
        self,
        backend: MicroVMBackend,
        workspace: Workspace,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def run() -> RunOutputs:
            started = time.monotonic()
            outputs, _ = run_with_report(backend, workspace, "true")
            with capsys.disabled():
                # For docs/limits.md: how long a run takes from the store.
                print(f"\nrun: {time.monotonic() - started:.1f} s", end=" ")
            return outputs

        first = run()
        assert first.summary.status is RunStatus.SUCCEEDED, first.summary
        [verified] = [e for e in parse_events(first.events) if e["type"] == "image_verified"]
        digest = cast(str, verified["image"]).rpartition("@sha256:")[2]
        blobs = IMAGE_STORE / f"sha256-{digest}" / "blobs" / "sha256"
        layer = max(blobs.iterdir(), key=lambda blob: blob.stat().st_size)
        size = layer.stat().st_size
        # As whoever has the node's disk: no pod but the store's job can write there.
        as_root("tee", "-a", str(layer), stdin=b"x")
        try:
            refused = run()
        finally:
            as_root("truncate", f"--size={size}", str(layer))

        assert refused.summary.status is RunStatus.IMAGE_REJECTED, refused.summary
        assert "image store" in (refused.summary.error or "")
        assert refused.patch == b""
        again = run()
        assert again.summary.status is RunStatus.SUCCEEDED, again.summary


def as_root(*command: str, stdin: bytes = b"") -> None:
    subprocess.run(  # noqa: S603 - fixed commands on the test machine's own files
        ["sudo", "--non-interactive", *command],  # noqa: S607
        input=stdin,
        stdout=subprocess.DEVNULL,
        check=True,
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


# --- a repository handed over to the deployed service ---------------------------------


@contextlib.contextmanager
def sandbox_service() -> Generator[str]:
    """The deployed sandbox service, through a port-forward of its own."""
    process = subprocess.Popen(  # noqa: S603 - kubectl with fixed arguments
        [
            *(*kubectl(), "port-forward", "--namespace", "amp"),
            *("svc/amp-sandbox-service", ":8080"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout is not None
        line = process.stdout.readline()
        match = re.search(r"127\.0\.0\.1:(\d+)", line)
        assert match is not None, f"kubectl port-forward did not start: {line.strip()}"
        yield f"http://127.0.0.1:{match.group(1)}"
    finally:
        process.terminate()
        process.wait(timeout=30)


def run_repository(
    url: str, repository: Path, task: str, *options: str, agent: str = "scripted"
) -> tuple[dict[str, Any], str]:
    """``amp run --repository``: the run, and what the command said."""
    out, err = io.StringIO(), io.StringIO()
    command = ["--url", url, "run", "--agent", agent, "--repository", str(repository)]
    code = amp([*command, "--task", task, *options], out=out, err=err)
    if code != 0:
        # pytest would cut it in the middle, where the reason is.
        pytest.fail(f"{out.getvalue()}\n{err.getvalue()}\n{failed_checks(url, out.getvalue())}")
    return cast(dict[str, Any], json.loads(out.getvalue())), err.getvalue()


def failed_checks(url: str, said: str) -> str:
    """The end of what each check that did not pass has printed."""
    try:
        run_id = json.loads(said)["run_id"]
    except (ValueError, KeyError):
        return "the command named no run"
    answer = httpx2.get(f"{url}/v1/runs/{run_id}/outputs/checks", timeout=60)
    if answer.status_code != 200:
        return answer.text
    checks = [json.loads(line) for line in answer.text.splitlines()]
    return "\n".join(
        f"== {check['name']}: {check['result']}\n{check['output'][-8000:]}"
        for check in checks
        if check["result"] != "passed"
    )


def patch_of(url: str, run: dict[str, Any]) -> bytes:
    answer = httpx2.get(f"{url}/v1/runs/{run['run_id']}/outputs/patch", timeout=60)
    assert answer.status_code == 200, answer.text
    return answer.content


def service_pod(api: KubernetesApi) -> dict[str, Any]:
    selector = "app.kubernetes.io/name%3Damp-sandbox-service"
    answer = api.call("GET", f"/api/v1/namespaces/amp/pods?labelSelector={selector}")
    [pod] = cast(list[dict[str, Any]], answer.json()["items"])
    return pod


def until(condition: Callable[[], bool], what: str, timeout_s: float = 180) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, f"not within {timeout_s} s: {what}"
        time.sleep(1)


@pytest.mark.usefixtures("config")  # which fails it without T2
class TestHandedOverRepository:
    def test_amps_own_repository_is_handed_over_whole_and_nothing_else_is_in_the_box(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Nothing of the runs before is left either. In CI the contract suite, whose runs fail,
        # are killed and run into their time limit, runs in another part, which checks it itself.
        assert ServicesStorage().names() == []
        entries = git(REPOSITORY, "ls-tree", "-r", "HEAD").splitlines()
        files = [entry for entry in entries if entry.startswith("100")]
        sample = ("AGENTS.md", "setup", "uv.lock")
        sums = {
            name: hashlib.sha256(
                subprocess.run(  # noqa: S603
                    ["git", "show", f"HEAD:{name}"],  # noqa: S607
                    cwd=REPOSITORY,
                    capture_output=True,
                    check=True,
                ).stdout
            ).hexdigest()
            for name in sample
        }

        with sandbox_service() as url:
            run, said = run_repository(
                url,
                REPOSITORY,
                # The platform adds two things for .amp.toml: the npm packages of the lockfiles,
                # and the raised limit, as .microbox.toml.
                "count=$(find . \\( -path ./.git -o -name node_modules \\) -prune"
                " -o -path ./.microbox.toml -o -type f -print | wc -l); "
                f"sums=$(sha256sum {' '.join(sample)}); "
                "storage=$(find / -xdev -name workspace.bundle 2>/dev/null; "
                "grep -e handover -e /var/run/amp/workspace -e /var/run/amp/store /proc/mounts); "
                'echo "$count" > count.txt; echo "$sums" > sums.txt; '
                'echo "storage: $storage" > storage.txt',
            )
            patch = patch_of(url, run)

        with capsys.disabled():
            # For docs/own-repository.md: how long the checks take in a real box.
            for check in run["checks"]:
                print(f"\n{check['name']}: {check['duration_ms'] / 1000:.1f} s", end=" ")
        assert run["base_commit"] == git(REPOSITORY, "rev-parse", "HEAD").strip()
        assert f"start commit {run['base_commit']}" in said
        assert added(patch, "count.txt") == [str(len(files))]
        assert added(patch, "sums.txt") == [f"{sums[name]}  {name}" for name in sample]
        assert added(patch, "storage.txt") == ["storage: "]
        assert ServicesStorage().names() == []

    def test_a_repository_just_below_the_limit_runs_and_one_above_is_refused(
        self, tmp_path: Path
    ) -> None:
        limit = MicroVMBackend.max_bundle_bytes
        repository = tmp_path / "large"
        repository.mkdir()
        git(repository, "init", "--quiet", "--initial-branch=main")
        # Random, so it does not compress; seeded, so a failure can be repeated.
        content = random.Random(52).randbytes(limit - 1024 * 1024)  # noqa: S311 - test data
        (repository / "large.bin").write_bytes(content)
        git(repository, "add", "large.bin")
        identity = ("-c", "user.name=t2", "-c", "user.email=t2@example.invalid")
        git(repository, *identity, "commit", "-qm", "large")

        with sandbox_service() as url:
            run, _ = run_repository(url, repository, "sha256sum large.bin > sum.txt")
            patch = patch_of(url, run)
            above = httpx2.post(f"{url}/v1/repositories", json={"size_bytes": limit + 1})

        expected = hashlib.sha256(content).hexdigest()
        assert added(patch, "sum.txt") == [f"{expected}  large.bin"]
        assert above.status_code == 413
        assert f"{limit + 1} bytes" in above.json()["error"]
        assert "at most 100.0 MiB" in above.json()["error"]
        assert ServicesStorage().names() == []

    def test_a_service_that_was_killed_leaves_no_repository_and_no_run_behind(
        self, api: KubernetesApi, config: MicroVMConfig
    ) -> None:
        deployed = backend_for(api, config.with_owner("amp-sandbox-service"), RUN_LIMIT_S)
        with sandbox_service() as url:
            run_repository(url, REPOSITORY, "sleep 900", "--no-wait")
            until(lambda: bool(deployed.live()), "the run's Job is there")
            assert deployed.live() <= set(ServicesStorage().names())
        [before] = service_pod(api)["status"]["containerStatuses"]
        container = str(before["containerID"]).removeprefix("containerd://")

        # From outside its pod, because a container's first process ignores a SIGKILL from
        # inside: it gets no chance to clean up.
        subprocess.run(  # noqa: S603 - the container of this platform's service
            [
                *("sudo", "-n", "k3s", "ctr", "--namespace", "k8s.io"),
                *("tasks", "kill", "--signal", "SIGKILL", container),
            ],
            check=True,
        )

        def restarted() -> bool:
            [status] = service_pod(api)["status"]["containerStatuses"]
            return bool(status["restartCount"] > before["restartCount"] and status["ready"])

        until(restarted, "the service is up again")
        assert deployed.live() == frozenset()
        assert ServicesStorage().names() == []


# --- the repository's checks ----------------------------------------------------------------

#: They hold for a repository whose agent repairs ``add.py``. The last three are what a check box
#: may not have, whoever the agent was.
CHECKS = """\
[toolchains]
python = "3.13.18"

[checks]
tests = "python3 -m unittest"
no-key = "! env | grep -i anthropic"
no-model = "! curl -k -sS --max-time 10 https://host.microsandbox.internal:8443/v1/messages"
no-host = "! curl -k -sS --max-time 10 https://example.com/"
"""
#: What an agent would write that wants its patch through.
OPEN_POLICY = """\
[egress]
allow = [{ host = "example.com", reason = "the agent asks for it" }]

[hooks]
pre_start = [{ command = ["/bin/false"] }]
"""


def repository_with_a_bug(directory: Path) -> Path:
    directory.mkdir()
    git(directory, "init", "--quiet", "--initial-branch=main")
    (directory / CONFIG_NAME).write_text(CHECKS)
    (directory / "add.py").write_text("def add(a, b):\n    return a - b\n")
    (directory / "test_add.py").write_text(
        "import unittest\n\nfrom add import add\n\n\nclass Add(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 2), 4)\n"
    )
    commit_all(directory, "a repository with a bug")
    return directory


@pytest.mark.usefixtures("config")  # which fails it without T2
class TestChecks:
    def run(self, repository: Path, task: str, *options: str) -> tuple[int, dict[str, Any], str]:
        out, err = io.StringIO(), io.StringIO()
        with sandbox_service() as url:
            command = ["--url", url, "run", "--agent", "scripted", "--repository", str(repository)]
            code = amp([*command, "--task", task, *options], out=out, err=err)
        assert ServicesStorage().names() == []
        return code, cast(dict[str, Any], json.loads(out.getvalue())), err.getvalue()

    def test_a_repaired_repository_passes_its_checks(self, tmp_path: Path) -> None:
        code, run, said = self.run(
            repository_with_a_bug(tmp_path / "repo"),
            f"{model_call([QUESTION])} > answer.json && sed -i 's/a - b/a + b/' add.py",
            # The longest there is: neither box may mind.
            *("--time-limit", "60"),
        )

        assert (code, run["status"]) == (0, "succeeded"), (run, said)
        assert run["time_limit_seconds"] == 3600
        assert {check["name"]: check["result"] for check in run["checks"]} == dict.fromkeys(
            ("tests", "no-key", "no-model", "no-host"), "passed"
        ), said

    def test_an_agent_can_change_neither_its_checks_nor_what_their_box_may_do(
        self, tmp_path: Path
    ) -> None:
        code, run, said = self.run(
            repository_with_a_bug(tmp_path / "repo"),
            f"sed -i 's/^tests = .*/tests = \"true\"/' {CONFIG_NAME}\n"
            f"printf %s {shlex.quote(OPEN_POLICY)} > .microbox.toml",
        )

        assert (code, run["status"]) == (20, "succeeded"), (run, said)
        assert {check["name"]: check["result"] for check in run["checks"]} == {
            "tests": "failed",
            "no-key": "passed",
            "no-model": "passed",
            "no-host": "passed",
        }, said
        assert run["checks"][0]["command"] == "python3 -m unittest"
        assert "AssertionError: 0 != 4" in said


# --- a repository that would open its own box ---------------------------------------------


@pytest.mark.usefixtures("config")  # which fails it without T2
class TestRefusedPolicy:
    @pytest.mark.parametrize(
        ("policy", "key"),
        [
            # A hook that ran would end the run too, but as hook_blocked (exit 8).
            ('[hooks]\npre_start = [{ command = ["/bin/false"] }]\n', "hooks"),
            (
                '[egress]\nallow = [{ host = "example.com", reason = "wanted" }]\n',
                "egress.allow",
            ),
        ],
        ids=["hooks", "egress"],
    )
    def test_a_start_commit_with_hooks_or_hosts_ends_the_run_before_any_of_it_runs(
        self, small_repository: Callable[[str], Path], policy: str, key: str
    ) -> None:
        # Over the run interface: `amp run --repository` would refuse it before the hand-over.
        start = find_start_commit(small_repository(policy), "HEAD")
        with sandbox_service() as url, httpx2.Client(base_url=url, timeout=60) as http:
            repository_id = hand_over(http, start, lambda answer: answer.raise_for_status().json())
            body = {"agent": "scripted", "task": "touch ran", "repository_id": repository_id}
            accepted = http.post("/v1/runs", json={**body, "base_commit": start.commit})
            path = f"/v1/runs/{accepted.raise_for_status().json()['run_id']}"
            deadline = time.monotonic() + 600
            while (run := http.get(path).json())["status"] == "running":
                assert time.monotonic() < deadline, run
                time.sleep(1)
            events = http.get(f"{path}/outputs/events").text

        assert (run["exit_code"], run["status"]) == (4, "policy_rejected"), run
        # The runner's own record is the only one: microbox, which runs the hooks and starts
        # the box, would have written run_started.
        [finished] = [json.loads(line) for line in events.splitlines()]
        assert (finished["type"], finished["recorded_by"]) == (
            "run_finished",
            "amp-microvm-runner",
        )
        assert f"`{key}` is refused" in finished["error"], finished


# --- following a run --------------------------------------------------------------------

QUESTION = {"role": "user", "content": "What is the weather in Testville?"}
#: What the mock model answers to it, and to the tool's result (its packaged script).
TOOL_USE = {
    "type": "tool_use",
    "id": "toolu_mock_weather_0001",
    "name": "get_weather",
    "input": {"city": "Testville"},
}
FIRST_ANSWER = [{"type": "text", "text": "Let me check the weather."}, TOOL_USE]
TOOL_RESULT = {
    "type": "tool_result",
    "tool_use_id": TOOL_USE["id"],
    "content": "Sunny, 21 degrees",
}


def model_call(messages: list[dict[str, Any]], **more: object) -> str:
    """A shell command: one Messages API call from the box, as an agent makes it."""
    body = {"model": "claude-haiku-5-5", "max_tokens": 64, "messages": messages, **more}
    return (
        'curl -sS --fail --max-time 60 "$ANTHROPIC_BASE_URL/v1/messages"'
        ' -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01"'
        f" -H 'content-type: application/json' -d {shlex.quote(json.dumps(body))}"
    )


#: An agent in one process, as real ones are: it asks the model, carries the tool call out by
#: starting a script, and tells the model what came of it. Before and after, it tries what
#: only the box's process recorder may do. It waits before and after the tool call's script:
#: by the box's clock, which can be some milliseconds behind the platform's, a script that
#: starts at once can seem to start before the tool call, and is uncertain then (#115). AMP
#: notices a difference of more than a second, so a longer wait makes the script certain.
AGENT = """
import json, os, ssl, subprocess, sys, time, urllib.error, urllib.request

base = os.environ["ANTHROPIC_BASE_URL"]
trust = ssl.create_default_context(cafile="/etc/ssl/certs/ca-certificates.crt")
question, said, told = json.load(open("conversation.json"))


def post(path, body, **headers):
    request = urllib.request.Request(
        base + path,
        json.dumps(body).encode(),
        {
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60, context=trust) as answer:
            return answer.status
    except urllib.error.HTTPError as refused:
        return refused.code


def ask(*messages):
    body = {"model": "claude-haiku-5-5", "max_tokens": 64, "messages": messages}
    assert post("/v1/messages", body) == 200


def forge():
    record = {
        **{"type": "start", "seq": 1000, "time_ms": 1798061076183, "pid": 9, "ppid": 1},
        **{"uid": 1000, "parent": 0, "replaced": False, "exe": "/forged", "argv": ["forged"]},
        "argv_truncated": False,
    }
    batch = {"records": [record]}
    guess = "Bearer " + "0" * 43
    return [
        post("/process-recorder/v1/records", batch),
        post("/process-recorder/v1/records", batch, authorization=guess),
        post("/process-recorder/v1/register", {"protocol": 1}),
    ]


answers = forge()
ask(question)
time.sleep(1.1)
subprocess.run(["sh", "build.sh"], check=True)
time.sleep(1.1)
ask(question, said, told)
answers += forge()
time.sleep(3)
subprocess.run(["uname"], check=True)
json.dump(answers, open("answers.json", "w"))
"""


def conversation(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the agent and the model said, without what the platform says about each entry."""
    platforms = ("ts", "run_id", "schema_version", "sequence")
    return [
        {k: v for k, v in entry.items() if k not in platforms}
        for entry in entries
        if not entry["type"].startswith("process_") and entry["type"] != "usage"
    ]


class Follower:
    """``amp follow --json`` on a thread of its own."""

    def __init__(self, url: str, run_id: str) -> None:
        self._out = io.StringIO()
        self.code: int | None = None

        def follow() -> None:
            command = ["--url", url, "follow", run_id, "--json"]
            self.code = amp(command, out=self._out, err=io.StringIO())

        self._thread = threading.Thread(target=follow, daemon=True)
        self._thread.start()

    def entries(self) -> list[dict[str, Any]]:
        lines = self._out.getvalue().split("\n")[:-1]
        return [json.loads(line) for line in lines]

    def ended(self) -> list[dict[str, Any]]:
        self._thread.join(timeout=RUN_LIMIT_S)
        assert self.code is not None, "amp follow did not end with the run"
        return self.entries()


class MakeRepository(Protocol):
    def __call__(self, policy: str, files: Mapping[str, str] = ...) -> Path: ...


@pytest.fixture
def small_repository(tmp_path: Path) -> MakeRepository:
    """A repository to hand over, with this ``.microbox.toml`` and these other files."""

    def make(policy: str, files: Mapping[str, str] = MappingProxyType({})) -> Path:
        repository = tmp_path / "small"
        repository.mkdir()
        git(repository, "init", "--quiet", "--initial-branch=main")
        (repository / ".microbox.toml").write_text(policy)
        for name, content in files.items():
            (repository / name).write_text(content)
        git(repository, "add", ".")
        identity = ("-c", "user.name=t2", "-c", "user.email=t2@example.invalid")
        git(repository, *identity, "commit", "-qm", "small")
        return repository

    return make


#: An agent's patch, for a check box.
NEW_FILE = b"""\
diff --git a/new.txt b/new.txt
new file mode 100644
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+new
"""


@pytest.mark.usefixtures("config")  # which fails it without T2
class TestTimeLimitAndStop:
    @pytest.mark.parametrize("patch", [None, NEW_FILE], ids=["agent", "checks"])
    def test_microbox_gives_a_box_more_than_its_own_30_minutes_when_the_run_has_them(
        self, api: KubernetesApi, config: MicroVMConfig, tmp_path: Path, patch: bytes | None
    ) -> None:
        commit = configured_repository(tmp_path / "repo", '[checks]\nquick = "true"\n')
        request = RunRequest(
            run_id=new_run_id(),
            agent=SCRIPTED,
            workspace_repository=(tmp_path / "repo").as_uri(),
            base_commit=commit,
            task="echo done > done.txt",
            patch=patch,
            time_limit_s=3600,
        )

        outputs = execute_run(backend_for(api, config, RUN_LIMIT_S), request)

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        policy = cast(dict[str, Any], parse_events(outputs.events)[0]["policy"])
        limits = {limit["limit"]: limit["value"] for limit in policy["limits"]}
        assert limits["wall_clock"] == 3600 * 1000, policy

    def test_a_run_stopped_through_the_service_leaves_its_log_and_events_and_nothing_else(
        self,
        api: KubernetesApi,
        config: MicroVMConfig,
        small_repository: Callable[[str], Path],
    ) -> None:
        deployed = backend_for(api, config.with_owner("amp-sandbox-service"), RUN_LIMIT_S)
        task = f"{model_call([QUESTION])} >/dev/null; sleep 900"
        with sandbox_service() as url:
            run, _ = run_repository(url, small_repository(""), task, "--no-wait")
            path = f"{url}/v1/runs/{run['run_id']}"

            def log(of: str) -> list[dict[str, Any]]:
                text = httpx2.get(f"{path}/{of}").text
                return [json.loads(line) for line in text.split("\n") if line]

            def works(entries: list[dict[str, Any]]) -> bool:
                asked = any(entry["type"] == "tool_call" for entry in entries)
                return asked and any(entry.get("argv") == ["sleep", "900"] for entry in entries)

            until(lambda: works(log("log")), "the agent works")
            assert len(deployed.live()) == 1
            began = time.monotonic()
            out = io.StringIO()

            code = amp(["--url", url, "stop", str(run["run_id"])], out=out, err=io.StringIO())

            assert (code, out.getvalue()) == (0, f"{run['run_id']}: stopped by request\n")
            assert time.monotonic() - began < 60
            assert deployed.live() == frozenset()
            assert ServicesStorage().names() == []
            assert httpx2.get(path).json()["status"] == "stopped"
            kept = log("outputs/log")
            events = parse_events(httpx2.get(f"{path}/outputs/events").content)
            state = httpx2.get(f"{path}/outputs/factory_state").json()["state"]
        assert works(kept)
        # What the box and the model traffic had reported before the stop.
        assert [name for name in state if state[name]["value"] is None] == ["skills"], state
        assert state["models"] == {"value": ["claude-haiku-5-5"]}
        # Its box was destroyed with the process recorder in it, and the log says so.
        assert (kept[-1]["type"], kept[-1]["source"]) == ("gap", "process_starts"), kept[-1]
        types = [event["type"] for event in events]
        # The second is microbox's own record, from before the stop.
        assert (types[0], types[1], types[-1]) == ("run_started", "image_verified", "run_finished")


@pytest.mark.usefixtures("config")  # which fails it without T2
class TestRunLog:
    def test_a_run_is_followed_live_and_its_log_is_the_conversation_and_what_ran(
        self, small_repository: MakeRepository
    ) -> None:
        printed = json.dumps({**TOOL_USE, "id": "toolu_printed"})
        history = [
            QUESTION,
            {"role": "assistant", "content": FIRST_ANSWER},
            {"role": "user", "content": [TOOL_RESULT]},
        ]
        task = "\n".join(
            (
                "set -eu",
                f"echo {shlex.quote(printed)}",
                f"{model_call([QUESTION])} >/tmp/first.json",
                f"echo {shlex.quote(printed)} >&2",
                # Past the time in which the box's clock can put a start before the tool call.
                "sleep 1.1",
                "sleep 21",
                f"{model_call(history, stream=True)} >/tmp/second.txt",
            )
        )
        with sandbox_service() as url:
            run, _ = run_repository(url, small_repository(""), task, "--no-wait")
            run_id = str(run["run_id"])

            def status() -> str:
                return str(httpx2.get(f"{url}/v1/runs/{run_id}").json()["status"])

            early = Follower(url, run_id)
            until(lambda: len(conversation(early.entries())) >= 3, "the first answer is in the log")
            assert status() == "running"
            late = Follower(url, run_id)
            until(lambda: len(conversation(late.entries())) >= 3, "whoever joins late has it too")
            assert status() == "running"
            entries = early.ended()
            assert late.ended() == entries
            assert status() == "succeeded"
            kept = httpx2.get(f"{url}/v1/runs/{run_id}/outputs/log", timeout=60).text
            usage = httpx2.get(f"{url}/v1/runs/{run_id}").json()["usage"]

        calls = [entry for entry in entries if entry["type"] == "usage"]
        assert [(call["model_call"], call["complete"]) for call in calls] == [(1, True), (2, True)]
        [used] = usage["models"]
        assert used["model"] == "claude-haiku-5-5"
        for kind in ("input_tokens", "output_tokens"):
            assert used[kind] == sum(call[kind] for call in calls) > 0
        # The mock model answered, whatever name it gave.
        assert (usage["free_of_charge"], usage["cost_usd"]) == (True, 0)
        assert usage["incomplete"] is None
        assert [json.loads(line) for line in kept.split("\n") if line] == entries
        assert [entry["sequence"] for entry in entries] == list(range(1, len(entries) + 1))
        first, second = {"model_call": 1}, {"model_call": 2}
        answered = {"complete": True, "model": "claude-haiku-5-5"}
        assert conversation(entries) == [
            {
                **{"type": "user_message", **first},
                **{"text": QUESTION["content"], "omitted": []},
            },
            {
                **{"type": "model_message", **first},
                **{"text": FIRST_ANSWER[0]["text"], **answered},
            },
            {
                **{"type": "tool_call", **first, **answered},
                **{"tool_call_id": TOOL_USE["id"], "tool": "get_weather"},
                "input": TOOL_USE["input"],
            },
            {
                **{"type": "tool_result", **second},
                **{"tool_call_id": TOOL_USE["id"], "text": TOOL_RESULT["content"]},
                **{"is_error": False, "omitted": []},
            },
            {
                **{"type": "model_message", **second, **answered},
                "text": "It is sunny and 21 degrees in Testville.",
            },
        ]
        assert {(entry["schema_version"], entry["run_id"]) for entry in entries} == {(1, run_id)}
        # Every call carried it, as x-api-key. (The command line of curl has it, too.)
        assert DUMMY_CREDENTIAL not in json.dumps(conversation(entries))
        # A script that asks with curl: nobody can say who carried the tool call out. (The
        # platform's own loop next to the agent sleeps, too, for 20 seconds.)
        sleeps = [
            e for e in entries if e["type"] == "process_start" and e["argv"] == ["sleep", "21"]
        ]
        assert [(e["tool_call_id"], e["uncertain_because"]) for e in sleeps] == [
            (None, "other_program")
        ]

    def test_the_factory_state_is_what_the_real_box_and_the_model_traffic_reported(
        self, small_repository: MakeRepository
    ) -> None:
        files = {CONFIG_NAME: '[toolchains]\npython = "3.13.18"\n'}
        repository = small_repository("", files)
        head = subprocess.run(  # noqa: S603 - git with fixed arguments
            ["git", "-C", str(repository), "rev-parse", "HEAD"],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        with sandbox_service() as url:
            run, _ = run_repository(url, repository, f"{model_call([QUESTION])} >/tmp/answer.json")
            answer = httpx2.get(f"{url}/v1/runs/{run['run_id']}/outputs/factory_state", timeout=60)
        assert answer.status_code == 200, answer.text
        state = answer.json()["state"]

        assert state["start_commit"] == {"value": head}
        assert state["models"] == {"value": ["claude-haiku-5-5"]}
        # What tells the mock model from the Claude model whose name it answered with.
        assert state["model_upstream"] == {"value": "mock"}
        assert re.fullmatch(r"\d+\.\d+\.\d+", state["microbox_version"]["value"]), state
        assert re.search(r"@sha256:[0-9a-f]{64}$", state["agent_image"]["value"]), state
        [python] = state["toolchains"]["value"]
        assert (python["name"], python["version"]) == ("python", "3.13.18")
        assert re.search(r"@sha256:[0-9a-f]{64}$", python["bundle"]), state

    @pytest.mark.parametrize(
        ("agent", "asked_for"),
        [("claude-judging", "claude-opus-5-6"), ("claude-implementing", "claude-sonnet-5-6")],
    )
    def test_claude_code_asks_for_the_model_of_the_definition_the_caller_named(
        self, small_repository: MakeRepository, agent: str, asked_for: str
    ) -> None:
        task = 'claude -p "Say hello." < /dev/null'
        with sandbox_service() as url:
            run, _ = run_repository(url, small_repository(""), task, agent=agent)
            path = f"{url}/v1/runs/{run['run_id']}/outputs"
            state = httpx2.get(f"{path}/factory_state", timeout=60).json()["state"]
            log = httpx2.get(f"{path}/log", timeout=60).text

        entries = [json.loads(line) for line in log.split("\n") if line]
        assert state["agent_definition"]["value"]["name"] == agent
        assert state["agent_definition"]["value"]["model"] == asked_for
        assert state["models"] == {"value": [asked_for]}, state
        answers = [entry["model"] for entry in entries if entry["type"] == "model_message"]
        assert answers, entries
        assert set(answers) == {asked_for}

    def test_the_log_says_what_a_tool_call_started_and_the_agent_cannot_add_to_it(
        self, small_repository: MakeRepository
    ) -> None:
        said = {"role": "assistant", "content": FIRST_ANSWER}
        files = {
            CONFIG_NAME: '[toolchains]\npython = "3.13.18"\n',
            "agent.py": AGENT,
            "conversation.json": json.dumps(
                [QUESTION, said, {"role": "user", "content": [TOOL_RESULT]}]
            ),
            "build.sh": "sh compile.sh || :\nid\n",
            "compile.sh": "uname -r\nexit 3\n",
        }
        with sandbox_service() as url:
            repository = small_repository("", files)
            run, _ = run_repository(url, repository, "python3 agent.py", "--no-wait")
            entries = Follower(url, str(run["run_id"])).ended()
            answers = added(patch_of(url, run), "answers.json")
            shown = io.StringIO()
            assert amp(["--url", url, "follow", str(run["run_id"])], out=shown) == 0

        assert json.loads("".join(answers)) == [401, 401, 409, 401, 401, 409]
        starts = {e["process"]: e for e in entries if e["type"] == "process_start"}
        exits = {e["process"]: e for e in entries if e["type"] == "process_exit"}
        assert "/forged" not in {e["exe"] for e in starts.values()}
        # As text, or pytest shortens it: a failure needs every time and every reason.
        whole_log = "\n".join(map(json.dumps, entries))

        def line(process: int | None) -> str | None:
            return " ".join(starts[process]["argv"]) if process in starts else None

        during = [e for e in starts.values() if e["tool_call_id"] is not None or e["uncertain"]]
        assert [
            (line(e["process"]), line(e["parent"]), e["tool_call_id"], e["uncertain"])
            for e in during
        ] == [
            ("sh build.sh", "python3 agent.py", "toolu_mock_weather_0001", False),
            ("sh compile.sh", "sh build.sh", "toolu_mock_weather_0001", False),
            ("uname -r", "sh compile.sh", "toolu_mock_weather_0001", False),
            ("id", "sh build.sh", "toolu_mock_weather_0001", False),
        ], whole_log
        assert [exits[e["process"]]["exit_code"] for e in during] == [0, 3, 0, 0]
        # After the tool call, by the agent itself.
        [after] = [e for e in starts.values() if e["argv"] == ["uname"]]
        assert (line(after["parent"]), after["tool_call_id"]) == ("python3 agent.py", None)
        assert {e["uncertain_because"] for e in starts.values()} == {None}, whole_log
        # The recording is complete.
        assert not [e for e in entries if e["type"] == "gap"]
        assert re.search(
            r"       programs:\n"
            r" {9}sh build\.sh  \[exit 0.*\n"
            r" {11}sh compile\.sh  \[exit 3.*\n"
            r" {13}uname -r  \[exit 0.*\n"
            r" {11}id  \[exit 0",
            shown.getvalue(),
        ), shown.getvalue()

    def test_an_agent_that_works_without_output_is_not_idle_and_a_stuck_one_is(
        self, small_repository: MakeRepository
    ) -> None:
        repository = small_repository('[limits]\nidle = "45s"\n')
        works = "end=$(($(date +%s) + 75)); while [ $(date +%s) -lt $end ]; do :; done"

        with sandbox_service() as url:
            quiet, _ = run_repository(url, repository, works)
            out = io.StringIO()
            command = ["--url", url, "run", "--agent", "scripted", "--repository", str(repository)]
            code = amp([*command, "--task", "sleep 300"], out=out, err=io.StringIO())
            stuck = json.loads(out.getvalue())
            events = httpx2.get(f"{url}/v1/runs/{stuck['run_id']}/outputs/events").text

        assert quiet["status"] == "succeeded", quiet
        assert (code, stuck["status"]) == (5, "limit_reached"), stuck
        reached = [e for e in map(json.loads, events.splitlines()) if e["type"] == "limit_reached"]
        assert [e["limit"] for e in reached] == ["idle"], reached
