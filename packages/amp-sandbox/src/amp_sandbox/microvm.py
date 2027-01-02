"""The microVM backend: SandboxBackend over agent-microbox in one Kubernetes Job per run.

Each sandbox is a Job in the run namespace (``amp-runs``) whose pod holds:

1. ``gate`` (init container, the runner image): waits until the pod's NetworkPolicy is
   enforced (:func:`amp_sandbox.microvm_runner.wait_for_policy`).
2. ``forwarder`` (native sidecar): the model path's first hop on the pod's loopback, TLS
   for ``host.microsandbox.internal``, the projected service-account token for the PII
   service's audience, ``--run-id`` the run's id. In a volume that only it mounts it keeps
   which process recorder has registered, so its restart lets nobody else register.
3. ``microbox`` (the runner image): the pinned, signed microbox CLI with ``msb`` and
   ``cosign``, ``/dev/kvm`` through the KVM device plugin's resource, running as
   :attr:`MicroVMConfig.runner_uid`, which must differ from the guest agent UID of every
   agent image (the spec, ADR-0004). It runs ``amp-microvm-runner run``.

The pod of a check box (:mod:`amp_sandbox.checks`) has no ``forwarder``, nothing the forwarder
needs, and another label, so that the NetworkPolicies let it reach no model either. It runs
``amp-microvm-runner check``.

Both mount the image store read-only: microbox takes the box image and the toolchains from it,
so neither pod reaches a registry or Sigstore (ADR-0022).

The backend's steps:

- ``fetch_packages`` reads the repository config and the lockfiles it names out of the bundle.
  With lockfiles, a pod of its own downloads the packages (:mod:`amp_sandbox.package_pods`)
  into a directory of the hand-over storage, which the pods of
  the run and of its check box mount read-only. ``remove_packages`` deletes it (ADR-0020).
- ``start`` puts the bundle of the base commit, the caller's or one made here (a base commit
  the repository lacks fails before anything exists), into the hand-over storage under the
  sandbox's id, then creates the Job and an immutable ConfigMap with the run's input, owned
  by the Job. The run pod mounts that one directory of the storage, read-only, into the
  ``microbox`` container; the box gets a copy of the files, never the mount.
- ``exec`` waits until the ``microbox`` container ended and reads the runner's result line
  from its log; a pod no node can schedule (no ``/dev/kvm``) fails it.
- ``collect`` returns the patch, the event file and the run summary, and the run's PII
  counts: the forwarder logs, for each model request the PII service scanned, how many
  PII values it detected (``pii_detections``, from the PII service's answer), and the
  backend sums them from the forwarder's log.
- ``stop`` puts a file next to the bundle, which the runner sees through the pod's mount:
  it ends the box and reports the events, and ``exec`` returns.
- ``destroy`` deletes the Job, its pods, the ConfigMap and the workspace in the hand-over
  storage and waits until they are gone: the pod's end ends every process of the box.
  Idempotent; safe during ``exec``.
- ``live`` lists the Jobs and pods this backend's owner label marks.

The model credential is the key proxy's; this backend never holds it.
"""

import base64
import binascii
import dataclasses
import json
import re
import secrets
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from amp_sandbox.backend import (
    BackendError,
    Check,
    CheckResult,
    CheckStatus,
    DenialCounts,
    ExecResult,
    PackagesId,
    PiiCounts,
    RunOutputs,
    RunRequest,
    RunStatus,
    RunSummary,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.handover import PACKAGES_SUBDIR, HandoverStorage
from amp_sandbox.jobs import (
    LABEL_OWNER,
    LABEL_SANDBOX,
    Jobs,
    container_ended,
    container_runs,
    input_name,
    pod_security,
    restricted,
    why,
)
from amp_sandbox.kubernetes import KubernetesApi, KubernetesError
from amp_sandbox.microvm_runner import (
    INPUT_DIR,
    STORE_DIR,
    WORK_DIR,
    WORKSPACE_DIR,
    parse_result,
    split_address,
)
from amp_sandbox.package_fetch import (
    PACKAGES_DIR,
)
from amp_sandbox.package_pods import PackagePodConfig, PackagePods, RunPackages, gate
from amp_sandbox.repository_config import (
    DEFAULT_LIMITS,
)
from amp_sandbox.workspace import (
    workspace_bundle,
)

#: The run pods of this backend; amp-microvm's NetworkPolicies select them by it.
RUN_POD_NAME = "amp-microvm-run"
#: The forwarder's CA, at the path microbox's amp-forwarder profile reads it from.
FORWARDER_CA_DIR = "/var/run/amp/forwarder"
FORWARDER_TOKEN_DIR = "/var/run/secrets/amp/forwarder"  # noqa: S105 - a mount path
FORWARDER_RECORDER_DIR = "/var/lib/amp/recorder"
#: How much longer than its limits a Job may live before Kubernetes ends it.
_DEADLINE_GRACE_S = 120
_DNS_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_QUANTITY = re.compile(r"([0-9]+)(Ki|Mi|Gi|Ti)?")
_UNITS = {None: 1, "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}
#: What of the run pod's memory and work volume is not the box's: microbox and the runner; the
#: image, the toolchains, the packages and the workspace, both with their copies.
_POD_MEMORY_MIB = 2 * 1024
_POD_WORK_MIB = 9 * 1024
#: The most virtual CPUs a repository config can ask for.
MAX_VCPUS = 8
#: Of the run pod's volumes, those that the pod of a check box has too.
_CHECK_VOLUMES = frozenset({"input", "image-store", "workspace", "work"})
_RESOURCE = re.compile(r"[a-z0-9.-]+/[a-z0-9_.-]+")
_PULL_POLICIES = frozenset({"Always", "IfNotPresent", "Never"})


class MicroVMConfigError(ValueError):
    """The backend's configuration is missing, malformed, or unsafe."""


class AgentUidCollisionError(MicroVMConfigError):
    """microbox would run as the guest agent's UID (see the spec, ADR-0004)."""


@dataclass(frozen=True)
class AgentImage:
    """What an agent definition's image means to microbox."""

    microbox_image: str
    """The pinned image name microbox boots (``--image``)."""
    agent_uid: int
    """The UID of the unprivileged ``agent`` user inside that image."""


@dataclass(frozen=True)
class MicroVMConfig:
    """The deployed configuration (the amp-sandbox-service chart renders it as TOML)."""

    namespace: str
    runner_image: str
    forwarder_image: str
    runner_uid: int
    policy_canary: str
    images: Mapping[str, AgentImage]
    image_pull_policy: str = "Never"
    kvm_resource: str = "devic.es/kvm"
    kvm_group: int = 0
    service_account: str = "forwarder"
    pii_audience: str = "amp-pii-service"
    forwarder_config_map: str = "amp-forwarder"
    forwarder_tls_secret: str = "amp-forwarder-tls"  # noqa: S105 - a Secret's name
    forwarder_ca_config_map: str = "amp-forwarder-ca"
    #: The claim in the run namespace on the hand-over storage.
    handover_claim: str = "amp-handover"
    #: The claim in the run namespace on the image store (ADR-0022).
    store_claim: str = "amp-image-store"
    setup_allowance_s: int = 900
    memory_limit: str = "10Gi"
    work_size_limit: str = "26Gi"
    owner: str = "amp-sandbox-service"

    def __post_init__(self) -> None:
        for name in ("namespace", "service_account", "forwarder_config_map",
                     "forwarder_tls_secret", "forwarder_ca_config_map", "handover_claim",
                     "store_claim", "owner"):  # fmt: skip
            if not _DNS_LABEL.fullmatch(getattr(self, name)):
                raise MicroVMConfigError(f"{name} must be a DNS label")
        for name in ("runner_image", "forwarder_image", "pii_audience"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or value.startswith("-"):
                raise MicroVMConfigError(f"{name} must be a non-empty string")
        if self.image_pull_policy not in _PULL_POLICIES:
            raise MicroVMConfigError(f"image_pull_policy must be one of {sorted(_PULL_POLICIES)}")
        if not _RESOURCE.fullmatch(self.kvm_resource):
            raise MicroVMConfigError("kvm_resource must be an extended resource name")
        for name in ("memory_limit", "work_size_limit"):
            if not _QUANTITY.fullmatch(getattr(self, name)):
                raise MicroVMConfigError(f"{name} must be a quantity such as 6Gi")
        try:
            split_address(self.policy_canary)
        except ValueError as error:
            raise MicroVMConfigError(f"policy_canary: {error}") from error
        if type(self.kvm_group) is not int or self.kvm_group < 0:
            raise MicroVMConfigError("kvm_group must be a GID (0: none)")
        if type(self.setup_allowance_s) is not int or self.setup_allowance_s <= 0:
            raise MicroVMConfigError("setup_allowance_s must be a positive integer")
        if type(self.runner_uid) is not int or self.runner_uid <= 0:
            raise MicroVMConfigError("runner_uid must be a UID other than root")
        if not self.images:
            raise MicroVMConfigError("images must map at least one agent image")
        for name, image in self.images.items():
            if not image.microbox_image or image.microbox_image.startswith("-"):
                raise MicroVMConfigError(f"images.{name}.microbox_image must be an image name")
            if type(image.agent_uid) is not int or image.agent_uid < 0:
                raise MicroVMConfigError(f"images.{name}.agent_uid must be a UID")
            if image.agent_uid == self.runner_uid:
                raise AgentUidCollisionError(
                    f"runner_uid {self.runner_uid} is the guest agent UID of images.{name}:"
                    " microbox must run under a UID other than the guest agent UID (see the"
                    " spec, ADR-0004)"
                )

    @property
    def packages(self) -> PackagePodConfig:
        """The pods of the package fetch, from the runner's image."""
        return PackagePodConfig(
            namespace=self.namespace,
            image=self.runner_image,
            uid=self.runner_uid,
            policy_canary=self.policy_canary,
            handover_claim=self.handover_claim,
            image_pull_policy=self.image_pull_policy,
            owner=self.owner,
        )

    @property
    def max_limits(self) -> dict[str, int]:
        """The highest limits a repository config can set: what fits into the run pod, and
        never less than a box has by default."""
        fits = {
            "vcpus": MAX_VCPUS,
            "memory_mib": _mebibytes(self.memory_limit) - _POD_MEMORY_MIB,
            "disk_mib": _mebibytes(self.work_size_limit) - _POD_WORK_MIB,
        }
        return {name: max(default, fits[name]) for name, default in DEFAULT_LIMITS.items()}

    @classmethod
    def from_toml(cls, text: str) -> "MicroVMConfig":
        try:
            document = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise MicroVMConfigError(f"not TOML: {error}") from error
        known = set(cls.__dataclass_fields__)
        unknown = set(document) - known
        if unknown:
            raise MicroVMConfigError(f"unknown keys: {sorted(unknown)}")
        raw_images = document.pop("images", None)
        if not isinstance(raw_images, dict):
            raise MicroVMConfigError("images must be a table of [images.<agent image>]")
        images: dict[str, AgentImage] = {}
        for name, entry in cast(dict[str, object], raw_images).items():
            if not isinstance(entry, dict) or set(cast(dict[str, object], entry)) != {
                "microbox_image",
                "agent_uid",
            }:
                raise MicroVMConfigError(
                    f"images.{name} must have exactly microbox_image and agent_uid"
                )
            fields = cast(dict[str, object], entry)
            images[name] = AgentImage(
                microbox_image=cast(str, fields["microbox_image"]),
                agent_uid=cast(int, fields["agent_uid"]),
            )
        try:
            # Each field's type is checked in __post_init__.
            build = cast(Callable[..., MicroVMConfig], cls)
            return build(images=images, **document)
        except TypeError as error:
            raise MicroVMConfigError(str(error)) from error

    def with_owner(self, owner: str) -> "MicroVMConfig":
        """The same configuration under another owner label (T2 runs next to the service)."""
        return dataclasses.replace(self, owner=owner)


def _mebibytes(quantity: str) -> int:
    matched = _QUANTITY.fullmatch(quantity)
    assert matched is not None  # noqa: S101 - MicroVMConfig's rule
    return int(matched[1]) * _UNITS[matched[2]] // _UNITS["Mi"]


def new_sandbox_id() -> SandboxId:
    return SandboxId(f"mvm-{secrets.token_hex(8)}")


def job_deadline_s(config: MicroVMConfig, wall_clock_limit_ms: int) -> int:
    """How long the Job may live: setup, the run's limit and a grace for the result."""
    return config.setup_allowance_s + -(-wall_clock_limit_ms // 1000) + _DEADLINE_GRACE_S


def _labels(config: MicroVMConfig, sandbox: SandboxId, request: RunRequest) -> dict[str, str]:
    return {
        "app.kubernetes.io/name": RUN_POD_NAME,
        "app.kubernetes.io/part-of": "amp",
        # amp-base: the run pods' egress to the PII service, which a check box does not have.
        "app.kubernetes.io/component": "run" if request.patch is None else "check",
        LABEL_SANDBOX: sandbox,
        LABEL_OWNER: config.owner,
    }


def job_manifest(
    config: MicroVMConfig, sandbox: SandboxId, request: RunRequest, wall_clock_limit_ms: int
) -> dict[str, object]:
    """The run's Job. Every security property of a run pod is set here, nowhere else."""
    labels = _labels(config, sandbox, request)
    checks = request.patch is not None
    security = pod_security(config.runner_uid)
    if config.kvm_group:
        # The host's kvm group, so the device node the plugin passes in opens read-write.
        security["supplementalGroups"] = [config.kvm_group]
    forwarder = {
        "name": "forwarder",
        "image": config.forwarder_image,
        "imagePullPolicy": config.image_pull_policy,
        # A native sidecar: started before microbox, stopped when it has ended.
        "restartPolicy": "Always",
        "args": ["--run-id", request.run_id, "--recorder-dir", FORWARDER_RECORDER_DIR],
        "securityContext": restricted(65532),
        "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
        "volumeMounts": [
            {
                "name": "forwarder-config",
                "mountPath": "/etc/forwarder/config.toml",
                "subPath": "config.toml",
                "readOnly": True,
            },
            {"name": "forwarder-tls", "mountPath": "/etc/forwarder/tls", "readOnly": True},
            {"name": "forwarder-token", "mountPath": FORWARDER_TOKEN_DIR, "readOnly": True},
            {"name": "forwarder-recorder", "mountPath": FORWARDER_RECORDER_DIR},
        ],
    }
    microbox: dict[str, object] = {
        "name": "microbox",
        "image": config.runner_image,
        "imagePullPolicy": config.image_pull_policy,
        "command": ["amp-microvm-runner", "check" if checks else "run"],
        "securityContext": restricted(),
        "resources": {
            "requests": {"cpu": "500m", "memory": "1Gi"},
            "limits": {"memory": config.memory_limit, config.kvm_resource: "1"},
        },
        "volumeMounts": [
            {"name": "input", "mountPath": str(INPUT_DIR), "readOnly": True},
            # This run's directory of the hand-over storage and no other run's.
            {
                "name": "workspace",
                "mountPath": str(WORKSPACE_DIR),
                "subPath": sandbox,
                "readOnly": True,
            },
            {"name": "forwarder-ca", "mountPath": FORWARDER_CA_DIR, "readOnly": True},
            {"name": "image-store", "mountPath": str(STORE_DIR), "readOnly": True},
            {"name": "work", "mountPath": str(WORK_DIR)},
        ],
    }
    volumes: list[dict[str, object]] = [
        {"name": "input", "configMap": {"name": input_name(sandbox), "defaultMode": 0o444}},
        {
            "name": "workspace",
            "persistentVolumeClaim": {"claimName": config.handover_claim, "readOnly": True},
        },
        {
            "name": "forwarder-ca",
            "configMap": {
                "name": config.forwarder_ca_config_map,
                "items": [{"key": "ca.pem", "path": "ca.pem"}],
                "defaultMode": 0o444,
            },
        },
        {"name": "forwarder-config", "configMap": {"name": config.forwarder_config_map}},
        {
            "name": "forwarder-tls",
            "secret": {"secretName": config.forwarder_tls_secret, "defaultMode": 0o440},
        },
        {
            "name": "forwarder-token",
            "projected": {
                "defaultMode": 0o440,
                "sources": [
                    {
                        "serviceAccountToken": {
                            "audience": config.pii_audience,
                            "expirationSeconds": 3600,
                            "path": "token",
                        }
                    }
                ],
            },
        },
        {"name": "forwarder-recorder", "emptyDir": {"sizeLimit": "1Mi"}},
        {
            "name": "image-store",
            "persistentVolumeClaim": {"claimName": config.store_claim, "readOnly": True},
        },
        {"name": "work", "emptyDir": {"sizeLimit": config.work_size_limit}},
    ]
    if checks:
        # No model path: neither its first hop, nor the pod's identity, nor the CA.
        volumes = [volume for volume in volumes if volume["name"] in _CHECK_VOLUMES]
        mounts = cast(list[dict[str, object]], microbox["volumeMounts"])
        microbox["volumeMounts"] = [mount for mount in mounts if mount["name"] in _CHECK_VOLUMES]
    if request.packages is not None:
        # The same for the agent's box and the check box, and no other run's.
        cast(list[dict[str, object]], microbox["volumeMounts"]).append(
            {
                "name": "workspace",
                "mountPath": str(PACKAGES_DIR),
                "subPath": f"{request.packages}/{PACKAGES_SUBDIR}",
                "readOnly": True,
            }
        )
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": sandbox, "namespace": config.namespace, "labels": labels},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": job_deadline_s(config, wall_clock_limit_ms),
            # A backstop if the service never destroys it; destroy normally comes first.
            "ttlSecondsAfterFinished": 3600,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    # The default one of the namespace is nobody to the PII service.
                    "serviceAccountName": "default" if checks else config.service_account,
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "terminationGracePeriodSeconds": 5,
                    "securityContext": security,
                    "initContainers": [gate(config.packages), *([] if checks else [forwarder])],
                    "containers": [microbox],
                    "volumes": volumes,
                },
            },
        },
    }


def run_input(
    config: MicroVMConfig, request: RunRequest, wall_clock_limit_ms: int
) -> dict[str, object]:
    """``run.json``: what the runner needs to know about the run."""
    image = config.images.get(request.agent.image)
    if image is None:
        raise BackendError(
            f"agent image {request.agent.image!r} has no microbox image in the microVM"
            f" backend's configuration (known: {sorted(config.images)})"
        )
    return {
        "run_id": request.run_id,
        "base_commit": request.base_commit,
        "task": request.task,
        "microbox_image": image.microbox_image,
        "profiles": list(request.agent.profiles),
        "agent_uid": image.agent_uid,
        "wall_clock_limit_ms": wall_clock_limit_ms,
        "max_limits": config.max_limits,
        "model": request.agent.model,
    }


@dataclass(frozen=True)
class RunnerReport:
    """What the run pod reported besides the outputs, for tests and diagnosis."""

    runner_uid: int | None
    forwarder_log: tuple[str, ...]
    microbox: object
    """microbox's exit code and ``--json`` summary, or what ``stop --all`` answered."""
    confinement: object
    """The runner's seccomp mode and AppArmor label (``/proc/self``)."""
    pod: object
    """The run pod as the API server last showed it."""


@dataclass
class _Sandbox:
    request: RunRequest
    outputs: RunOutputs | None = None
    report: RunnerReport | None = None
    destroyed: threading.Event = field(default_factory=threading.Event)


class MicroVMBackend:
    """A SandboxBackend whose sandboxes are Kubernetes Jobs running microbox."""

    #: The spec's limit for full mode (docs/spec/repository-runs.md, Workspace hand-over).
    max_bundle_bytes = 100 * 1024 * 1024
    why_no_process_recorder: str | None = None

    def __init__(
        self,
        *,
        api: KubernetesApi,
        config: MicroVMConfig,
        handover: HandoverStorage,
        wall_clock_limit_s: float,
        poll_interval_s: float = 1.0,
        unschedulable_timeout_s: float = 60.0,
        destroy_timeout_s: float = 120.0,
    ) -> None:
        self._config = config
        self._handover = handover
        self.wall_clock_limit_s = wall_clock_limit_s
        self._jobs = Jobs(
            api,
            namespace=config.namespace,
            owner=config.owner,
            needs=f" (a run pod needs {config.kvm_resource}, /dev/kvm through the KVM device"
            " plugin)",
            poll_interval_s=poll_interval_s,
            unschedulable_timeout_s=unschedulable_timeout_s,
            destroy_timeout_s=destroy_timeout_s,
        )
        self._packages = RunPackages(
            fetch=PackagePods(self._jobs, config.packages),
            handover=handover,
            max_bundle_bytes=self.max_bundle_bytes,
        )
        self._sandboxes: dict[SandboxId, _Sandbox] = {}
        self._lock = threading.Lock()

    # --- SandboxBackend ---------------------------------------------------------------

    def start(self, request: RunRequest) -> SandboxId:
        limit_ms = self._limit_ms(request)
        document = run_input(self._config, request, limit_ms)
        sandbox = new_sandbox_id()
        job = job_manifest(self._config, sandbox, request, limit_ms)
        try:
            with workspace_bundle(request, self.max_bundle_bytes) as bundle:
                # Before the Job: the kubelet mounts the directory when the pod starts.
                self._handover.place(sandbox, bundle, request.patch)
            created = self._jobs.call("POST", self._jobs.jobs, job)
            if created.status != 201:
                raise BackendError(
                    f"the API server did not create the run's Job: {created.message()}"
                )
        except OSError as error:
            self._remove_workspace(sandbox)
            raise BackendError(f"cannot store the run's workspace: {error}") from error
        except BackendError:
            self._remove_workspace(sandbox)
            raise
        with self._lock:
            self._sandboxes[sandbox] = _Sandbox(request)
        try:
            uid = cast(dict[str, object], created.json()["metadata"])["uid"]
            data = self._jobs.call(
                "POST",
                self._jobs.config_maps,
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": input_name(sandbox),
                        "namespace": self._config.namespace,
                        "labels": _labels(self._config, sandbox, request),
                        "ownerReferences": [
                            {"apiVersion": "batch/v1", "kind": "Job", "name": sandbox, "uid": uid}
                        ],
                    },
                    "immutable": True,
                    "data": {"run.json": json.dumps(document)},
                },
            )
            if data.status != 201:
                raise BackendError(f"the API server did not take the run's input: {data.message()}")
        except (BackendError, KeyError, KubernetesError) as error:
            self.destroy(sandbox)
            raise BackendError(f"the run did not start: {error}") from error
        return sandbox

    def exec(self, sandbox: SandboxId) -> ExecResult:
        box = self._get(sandbox)
        deadline = time.monotonic() + job_deadline_s(self._config, self._limit_ms(box.request))
        pod = self._jobs.ended_pod(sandbox, "microbox", deadline, box.destroyed)
        name = cast(str, cast(dict[str, object], pod["metadata"])["name"])
        result = parse_result(self._jobs.log(name, "microbox"))
        report = RunnerReport(
            runner_uid=_runner_uid(result),
            forwarder_log=tuple(self._jobs.log(name, "forwarder").splitlines()),
            microbox=None if result is None else result.get("microbox"),
            confinement=None if result is None else result.get("confinement"),
            pod=self._jobs.pod(sandbox) or pod,
        )
        box.report = report
        if result is None:
            raise BackendError(f"sandbox {sandbox} ended without a result: {why(pod)}")
        box.outputs = dataclasses.replace(_outputs(result), pii=_pii_counts(report.forwarder_log))
        status = box.outputs.summary.status
        limit = status is RunStatus.LIMIT_REACHED
        return ExecResult(exit_code=None if limit else int(status), limit_reached=limit)

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        box = self._get(sandbox)
        if box.outputs is None:
            raise BackendError(f"sandbox {sandbox} has not run its task")
        return box.outputs

    def report(self, sandbox: SandboxId) -> RunnerReport:
        """The run pod's report (runner UID, forwarder log), after ``exec``."""
        box = self._get(sandbox)
        if box.report is None:
            raise BackendError(f"sandbox {sandbox} has not run its task")
        return box.report

    def stop(self, sandbox: SandboxId) -> None:
        self._get(sandbox)
        pod = self._jobs.pod(sandbox)
        if pod is not None and container_ended(pod, "microbox"):
            return
        if pod is None or not container_runs(pod, "microbox"):
            raise BackendError(f"sandbox {sandbox} has not begun its task")
        try:
            self._handover.stop(sandbox)
        except OSError as error:
            raise BackendError(f"cannot tell sandbox {sandbox} to stop: {error}") from error

    def destroy(self, sandbox: SandboxId) -> None:
        with self._lock:
            box = self._sandboxes.pop(sandbox, None)
        if box is not None:
            box.destroyed.set()
        try:
            self._jobs.destroy(sandbox)
        finally:
            self._remove_workspace(sandbox)

    def _remove_workspace(self, sandbox: SandboxId) -> None:
        try:
            self._handover.remove(sandbox)
        except OSError as error:
            raise BackendError(f"cannot delete the workspace of {sandbox}: {error}") from error

    def live(self) -> frozenset[SandboxId]:
        return frozenset(self._jobs.listed())

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        return self._packages.fetch_packages(request)

    def remove_packages(self, packages: PackagesId) -> None:
        self._packages.remove_packages(packages)

    def _limit_ms(self, request: RunRequest) -> int:
        return max(1, int((request.time_limit_s or self.wall_clock_limit_s) * 1000))

    def _get(self, sandbox: SandboxId) -> _Sandbox:
        with self._lock:
            box = self._sandboxes.get(sandbox)
        if box is None:
            raise SandboxGoneError(f"sandbox {sandbox} does not exist")
        return box


def _runner_uid(result: dict[str, object] | None) -> int | None:
    if result is None:
        return None
    runner = result.get("runner")
    uid = cast(dict[str, object], runner).get("uid") if isinstance(runner, dict) else None
    return uid if type(uid) is int else None


def _pii_counts(forwarder_log: Sequence[str]) -> PiiCounts | None:
    """The run's PII counts from its forwarder's log, or None without a scanned request.

    Each ``request`` line of a model request the PII service scanned carries the number of
    PII values it detected (``pii_detections``, a non-negative integer); other lines, and
    lines without a valid count, are not counted.
    """
    requests = detections = 0
    for line in forwarder_log:
        try:
            record: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        fields = cast(dict[str, object], record)
        count = fields.get("pii_detections")
        if fields.get("event") != "request" or type(count) is not int or count < 0:
            continue
        requests += 1
        detections += count
    return PiiCounts(requests, detections) if requests else None


def _outputs(result: dict[str, object]) -> RunOutputs:
    try:
        summary = cast(dict[str, object], result["summary"])
        status = RunStatus[str(summary["status"]).upper()]
        if summary["exit_code"] != int(status):
            raise BackendError("the runner's exit_code does not match its status")
        denials = cast(dict[str, int], summary["denials"])
        error = summary.get("error")
        run_summary = RunSummary(
            run_id=str(summary["run_id"]),
            status=status,
            error=error if isinstance(error, str) else None,
            duration_ms=int(cast(int, summary["duration_ms"])),
            denials=DenialCounts(
                dns=int(denials["dns"]),
                tcp=int(denials["tcp"]),
                secret_violation=int(denials["secret_violation"]),
            ),
        )
        patch = base64.b64decode(cast(str, result["patch"]), validate=True)
        events = cast(str, result["events"]).encode()
        checks = tuple(_check(entry) for entry in cast(list[object], result["checks"]))
        check_results = tuple(
            _check_result(entry) for entry in cast(list[object], result["check_results"])
        )
    except (KeyError, TypeError, ValueError, binascii.Error) as error:
        raise BackendError(f"the runner's result is malformed: {error}") from error
    return RunOutputs(
        patch=patch,
        events=events,
        summary=run_summary,
        checks=checks,
        check_results=check_results,
    )


def _check(entry: object) -> Check:
    return Check(**cast(dict[str, str], entry))


def _check_result(entry: object) -> CheckResult:
    fields = dict(cast(dict[str, Any], entry))
    check, status = _check(fields.pop("check")), CheckStatus(fields.pop("status"))
    return CheckResult(check, status, **fields)


__all__ = [
    "AgentImage",
    "AgentUidCollisionError",
    "MicroVMBackend",
    "MicroVMConfig",
    "MicroVMConfigError",
    "RunnerReport",
    "job_manifest",
    "run_input",
]
