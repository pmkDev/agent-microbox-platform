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

The backend's steps:

- ``fetch_packages`` reads the repository config and the lockfiles it names out of the bundle.
  With lockfiles, a pod of its own downloads the packages (:func:`fetch_job_manifest`,
  ``amp-microvm-runner fetch``) into a directory of the hand-over storage, which the pods of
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
import logging
import re
import secrets
import shutil
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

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
    RunRefusedError,
    RunRequest,
    RunStatus,
    RunSummary,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.kubernetes import Answer, KubernetesApi, KubernetesError
from amp_sandbox.lockfiles import MAX_LOCKFILES_BYTES, shown
from amp_sandbox.microvm_runner import (
    BUNDLE_NAME,
    INPUT_DIR,
    PATCH_NAME,
    STOP_NAME,
    WORK_DIR,
    WORKSPACE_DIR,
    parse_result,
    split_address,
)
from amp_sandbox.package_cache import PackageCache
from amp_sandbox.package_fetch import (
    CACHE_DIR,
    LOCKFILES_DIR,
    MAX_FETCH_SECONDS,
    PACKAGES_DIR,
    write_request,
)
from amp_sandbox.repository_config import (
    DEFAULT_LIMITS,
    RepositoryConfigError,
    read_lockfiles,
    read_repository_config,
)
from amp_sandbox.workspace import (
    TooMuchMemoryError,
    remove_directory,
    start_commit_objects,
    workspace_bundle,
)

_LOG = logging.getLogger(__name__)

LABEL_SANDBOX = "amp.pmkdev.github.io/sandbox"
LABEL_OWNER = "amp.pmkdev.github.io/sandbox-owner"
#: The run pods of this backend; amp-microvm's NetworkPolicies select them by it.
RUN_POD_NAME = "amp-microvm-run"
#: The pods of the package fetch; one NetworkPolicy of amp-microvm is theirs alone.
FETCH_POD_NAME = "amp-package-fetch"
#: The forwarder's CA, at the path microbox's amp-forwarder profile reads it from.
FORWARDER_CA_DIR = "/var/run/amp/forwarder"
FORWARDER_TOKEN_DIR = "/var/run/secrets/amp/forwarder"  # noqa: S105 - a mount path
FORWARDER_RECORDER_DIR = "/var/lib/amp/recorder"
#: Of a fetch's directory in the hand-over storage: what its pod reads, and what it writes.
LOCKFILES_SUBDIR = "lockfiles"
PACKAGES_SUBDIR = "packages"
#: The package cache in the hand-over storage. It outlives the runs and the service.
PACKAGE_CACHE_NAME = "package-cache"
#: The pod's start, its gate and the downloads.
_FETCH_DEADLINE_S = MAX_FETCH_SECONDS + 300
_MAX_FETCH_ERROR = 4000
#: What the service reads of a fetch's log: the result is its last line. More could only come from
#: a fetch that was taken over, and would fill the service's memory.
_FETCH_LOG = {"tailLines": "20", "limitBytes": str(64 * 1024)}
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
_CHECK_VOLUMES = frozenset({"input", "workspace", "work"})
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
    setup_allowance_s: int = 900
    memory_limit: str = "10Gi"
    work_size_limit: str = "26Gi"
    owner: str = "amp-sandbox-service"

    def __post_init__(self) -> None:
        for name in ("namespace", "service_account", "forwarder_config_map",
                     "forwarder_tls_secret", "forwarder_ca_config_map", "handover_claim",
                     "owner"):  # fmt: skip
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


def input_name(sandbox: SandboxId) -> str:
    return f"{sandbox}-input"


def job_deadline_s(config: MicroVMConfig, wall_clock_limit_ms: int) -> int:
    """How long the Job may live: setup, the run's limit and a grace for the result."""
    return config.setup_allowance_s + -(-wall_clock_limit_ms // 1000) + _DEADLINE_GRACE_S


def _labels(config: MicroVMConfig, sandbox: SandboxId, request: RunRequest) -> dict[str, str]:
    return {
        # amp-microvm: microbox's fetch of its image, for a check box too.
        "app.kubernetes.io/name": RUN_POD_NAME,
        "app.kubernetes.io/part-of": "amp",
        # amp-base: the run pods' egress to the PII service, which a check box does not have.
        "app.kubernetes.io/component": "run" if request.patch is None else "check",
        LABEL_SANDBOX: sandbox,
        LABEL_OWNER: config.owner,
    }


def _restricted(run_as_user: int | None = None) -> dict[str, object]:
    context: dict[str, object] = {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "privileged": False,
        "capabilities": {"drop": ["ALL"]},
    }
    if run_as_user is not None:
        context["runAsUser"] = run_as_user
        context["runAsGroup"] = run_as_user
    return context


def _pod_security(config: MicroVMConfig) -> dict[str, object]:
    return {
        "runAsNonRoot": True,
        "runAsUser": config.runner_uid,
        "runAsGroup": config.runner_uid,
        "fsGroup": config.runner_uid,
        "seccompProfile": {"type": "RuntimeDefault"},
        "appArmorProfile": {"type": "RuntimeDefault"},
    }


def _gate(config: MicroVMConfig) -> dict[str, object]:
    """The first container of every pod: whatever follows starts behind the NetworkPolicy."""
    return {
        "name": "gate",
        "image": config.runner_image,
        "imagePullPolicy": config.image_pull_policy,
        "command": ["amp-microvm-runner", "gate", f"--canary={config.policy_canary}"],
        "securityContext": _restricted(),
        "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "64Mi"}},
    }


def fetch_job_manifest(config: MicroVMConfig, packages: PackagesId) -> dict[str, object]:
    """The Job of a package fetch: a pod that has the lockfiles and nothing else of the run, no
    credential, no ``/dev/kvm``, and a NetworkPolicy of its own."""
    labels = {
        "app.kubernetes.io/name": FETCH_POD_NAME,
        "app.kubernetes.io/part-of": "amp",
        "app.kubernetes.io/component": "package-fetch",
        LABEL_SANDBOX: packages,
        LABEL_OWNER: config.owner,
    }
    fetch = {
        "name": "fetch",
        "image": config.runner_image,
        "imagePullPolicy": config.image_pull_policy,
        "command": ["amp-microvm-runner", "fetch"],
        "securityContext": _restricted(),
        "resources": {
            "requests": {"cpu": "100m", "memory": "64Mi"},
            "limits": {"memory": "512Mi"},
        },
        # This fetch's directories of the hand-over storage and the package cache, nothing else.
        "volumeMounts": [
            {
                "name": "handover",
                "mountPath": str(LOCKFILES_DIR),
                "subPath": f"{packages}/{LOCKFILES_SUBDIR}",
                "readOnly": True,
            },
            {
                "name": "handover",
                "mountPath": str(PACKAGES_DIR),
                "subPath": f"{packages}/{PACKAGES_SUBDIR}",
            },
            {
                "name": "handover",
                "mountPath": str(CACHE_DIR),
                "subPath": PACKAGE_CACHE_NAME,
                "readOnly": True,
            },
        ],
    }
    pod = {
        "restartPolicy": "Never",
        # Nobody to the PII service, and without a token anyway.
        "serviceAccountName": "default",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "terminationGracePeriodSeconds": 1,
        "securityContext": _pod_security(config),
        "initContainers": [_gate(config)],
        "containers": [fetch],
        "volumes": [
            {"name": "handover", "persistentVolumeClaim": {"claimName": config.handover_claim}}
        ],
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": packages, "namespace": config.namespace, "labels": labels},
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": _FETCH_DEADLINE_S,
            "ttlSecondsAfterFinished": 3600,
            "template": {"metadata": {"labels": labels}, "spec": pod},
        },
    }


def job_manifest(
    config: MicroVMConfig, sandbox: SandboxId, request: RunRequest, wall_clock_limit_ms: int
) -> dict[str, object]:
    """The run's Job. Every security property of a run pod is set here, nowhere else."""
    labels = _labels(config, sandbox, request)
    checks = request.patch is not None
    pod_security = _pod_security(config)
    if config.kvm_group:
        # The host's kvm group, so the device node the plugin passes in opens read-write.
        pod_security["supplementalGroups"] = [config.kvm_group]
    forwarder = {
        "name": "forwarder",
        "image": config.forwarder_image,
        "imagePullPolicy": config.image_pull_policy,
        # A native sidecar: started before microbox, stopped when it has ended.
        "restartPolicy": "Always",
        "args": ["--run-id", request.run_id, "--recorder-dir", FORWARDER_RECORDER_DIR],
        "securityContext": _restricted(65532),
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
        "securityContext": _restricted(),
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
                    "securityContext": pod_security,
                    "initContainers": [_gate(config), *([] if checks else [forwarder])],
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


class HandoverStorage(Protocol):
    """The storage in the cluster through which a run pod gets its workspace: one directory
    per sandbox, named after it."""

    def place(self, sandbox: SandboxId, bundle: Path, patch: bytes | None) -> None:
        """Put ``bundle`` into the sandbox's new directory, and for a check box the ``patch``
        next to it. Raises OSError."""
        ...

    def place_lockfiles(
        self, packages: PackagesId, lockfiles: dict[str, bytes], toolchains: dict[str, str]
    ) -> None:
        """Make the fetch's directory: what its pod reads in :data:`LOCKFILES_SUBDIR`
        (:func:`amp_sandbox.package_fetch.write_request`), and :data:`PACKAGES_SUBDIR`, empty,
        which the pod can write; and the package cache, if there is none yet. Raises OSError."""
        ...

    def keep_packages(self, packages: PackagesId) -> None:
        """Put what the fetch got into the package cache, for later runs. Its pod must be gone."""
        ...

    def stop(self, sandbox: SandboxId) -> None:
        """Put the empty file :data:`STOP_NAME` into the sandbox's directory. Raises OSError."""
        ...

    def remove(self, name: SandboxId | PackagesId) -> None:
        """Delete a sandbox's or a fetch's directory, if there is one. Raises OSError."""
        ...

    @property
    def scratch(self) -> Path | None:
        """Where this process has room for a repository's objects; None for the system's place
        for temporary files."""
        ...


class HandoverDirectory:
    """The hand-over storage where this process has it mounted."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._cache = PackageCache(root / PACKAGE_CACHE_NAME)

    def place(self, sandbox: SandboxId, bundle: Path, patch: bytes | None) -> None:
        directory = self._root / sandbox
        # Who may enter is the storage's group (its set-group-id bit), the run pods' UID.
        directory.mkdir(mode=0o750)
        placed = directory / BUNDLE_NAME
        try:
            # No second copy of a repository that was handed over: it is in the same storage.
            placed.hardlink_to(bundle)
        except OSError:
            shutil.copyfile(bundle, placed)
        placed.chmod(0o640)
        if patch is not None:
            (directory / PATCH_NAME).write_bytes(patch)
            (directory / PATCH_NAME).chmod(0o640)

    def place_lockfiles(
        self, packages: PackagesId, lockfiles: dict[str, bytes], toolchains: dict[str, str]
    ) -> None:
        (self._root / PACKAGE_CACHE_NAME).mkdir(mode=0o750, exist_ok=True)
        directory = self._root / packages
        directory.mkdir(mode=0o750)
        (directory / LOCKFILES_SUBDIR).mkdir(mode=0o750)
        write_request(directory / LOCKFILES_SUBDIR, lockfiles, toolchains)
        writable = directory / PACKAGES_SUBDIR
        writable.mkdir(mode=0o750)
        # Whatever the umask is; the group stays the storage's.
        writable.chmod(writable.stat().st_mode | 0o070)

    def keep_packages(self, packages: PackagesId) -> None:
        self._cache.keep(self._root / packages / PACKAGES_SUBDIR)

    def stop(self, sandbox: SandboxId) -> None:
        (self._root / sandbox / STOP_NAME).touch(mode=0o640)

    def remove(self, name: SandboxId | PackagesId) -> None:
        remove_directory(self._root / name)

    @property
    def scratch(self) -> Path | None:
        return self._root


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
        self._api = api
        self._config = config
        self._handover = handover
        self.wall_clock_limit_s = wall_clock_limit_s
        self._poll_s = poll_interval_s
        self._unschedulable_s = unschedulable_timeout_s
        self._destroy_timeout_s = destroy_timeout_s
        self._sandboxes: dict[SandboxId, _Sandbox] = {}
        self._lock = threading.Lock()

    @property
    def _jobs(self) -> str:
        return f"/apis/batch/v1/namespaces/{self._config.namespace}/jobs"

    @property
    def _pods(self) -> str:
        return f"/api/v1/namespaces/{self._config.namespace}/pods"

    @property
    def _config_maps(self) -> str:
        return f"/api/v1/namespaces/{self._config.namespace}/configmaps"

    def _selector(self, sandbox: SandboxId | None = None) -> dict[str, str]:
        selector = f"{LABEL_OWNER}={self._config.owner}"
        if sandbox is not None:
            selector += f",{LABEL_SANDBOX}={sandbox}"
        return {"labelSelector": selector}

    def _call(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        query: dict[str, str] | None = None,
        timeout_s: float | None = None,
    ) -> Answer:
        try:
            return self._api.call(method, path, body, query=query, timeout_s=timeout_s)
        except KubernetesError as error:
            raise BackendError(str(error)) from error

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
            created = self._call("POST", self._jobs, job)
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
            data = self._call(
                "POST",
                self._config_maps,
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
        pod = self._ended_pod(sandbox, "microbox", deadline, box.destroyed)
        name = cast(str, cast(dict[str, object], pod["metadata"])["name"])
        result = parse_result(self._log(name, "microbox"))
        report = RunnerReport(
            runner_uid=_runner_uid(result),
            forwarder_log=tuple(self._log(name, "forwarder").splitlines()),
            microbox=None if result is None else result.get("microbox"),
            confinement=None if result is None else result.get("confinement"),
            pod=self._pod(sandbox) or pod,
        )
        box.report = report
        if result is None:
            raise BackendError(f"sandbox {sandbox} ended without a result: {_why(pod)}")
        box.outputs = dataclasses.replace(_outputs(result), pii=_pii_counts(report.forwarder_log))
        status = box.outputs.summary.status
        limit = status is RunStatus.LIMIT_REACHED
        return ExecResult(exit_code=None if limit else int(status), limit_reached=limit)

    def _ended_pod(
        self, sandbox: SandboxId, container: str, deadline: float, gone: threading.Event
    ) -> dict[str, object]:
        """The sandbox's pod once ``container`` has ended in it, or never will begin."""
        unschedulable_since: float | None = None
        stuck_since: float | None = None
        pod: dict[str, object] | None = None
        while True:
            if gone.is_set():
                raise SandboxGoneError(f"sandbox {sandbox} was destroyed during exec")
            job = self._call("GET", f"{self._jobs}/{sandbox}")
            if job.status == 404:
                raise SandboxGoneError(f"sandbox {sandbox} does not exist")
            pod = self._pod(sandbox)
            if pod is not None:
                if _container_ended(pod, container) or _init_failed(pod):
                    break
                if _unschedulable(pod):
                    unschedulable_since = unschedulable_since or time.monotonic()
                    if time.monotonic() - unschedulable_since > self._unschedulable_s:
                        raise BackendError(
                            f"no node can run sandbox {sandbox}: {_unschedulable(pod)}"
                            f" (a run pod needs {self._config.kvm_resource}, /dev/kvm through"
                            " the KVM device plugin)"
                        )
                else:
                    unschedulable_since = None
                stuck = stuck_container(pod)
                if stuck is not None:
                    stuck_since = stuck_since or time.monotonic()
                    if time.monotonic() - stuck_since > self._unschedulable_s:
                        raise BackendError(f"sandbox {sandbox} cannot start: {stuck}")
                else:
                    stuck_since = None
            if _job_failed(job):
                break
            if time.monotonic() > deadline:
                raise BackendError(f"sandbox {sandbox} did not finish within its deadline")
            gone.wait(self._poll_s)
        if pod is None:
            raise BackendError(f"sandbox {sandbox} ended without a pod: {_job_reason(job)}")
        return pod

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
        pod = self._pod(sandbox)
        if pod is not None and _container_ended(pod, "microbox"):
            return
        if pod is None or not _container_runs(pod, "microbox"):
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
            self._destroy_objects(sandbox)
        finally:
            self._remove_workspace(sandbox)

    def _remove_workspace(self, sandbox: SandboxId | PackagesId) -> None:
        try:
            self._handover.remove(sandbox)
        except OSError as error:
            raise BackendError(f"cannot delete the workspace of {sandbox}: {error}") from error

    def _destroy_objects(self, sandbox: SandboxId) -> None:
        gone = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Background"}
        self._expect_deleted(self._call("DELETE", f"{self._jobs}/{sandbox}", gone), sandbox)
        self._expect_deleted(
            self._call(
                "DELETE",
                self._pods,
                {"apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 1},
                query=self._selector(sandbox),
            ),
            sandbox,
        )
        self._expect_deleted(
            self._call("DELETE", f"{self._config_maps}/{input_name(sandbox)}"), sandbox
        )
        deadline = time.monotonic() + self._destroy_timeout_s
        while sandbox in self._listed(sandbox):
            if time.monotonic() > deadline:
                raise BackendError(
                    f"sandbox {sandbox} was not gone within {self._destroy_timeout_s} s"
                )
            time.sleep(0.5)

    def live(self) -> frozenset[SandboxId]:
        return frozenset(self._listed())

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        commit, stopped = request.base_commit, request.stopped
        try:
            with (
                workspace_bundle(request, self.max_bundle_bytes) as bundle,
                start_commit_objects(
                    bundle, commit, parent=self._handover.scratch, stopped=stopped
                ) as git_dir,
            ):
                config = read_repository_config(git_dir, commit)
                if config is None or not config.lockfiles:
                    return None
                lockfiles = read_lockfiles(
                    git_dir, commit, config, max_bytes=MAX_LOCKFILES_BYTES, stopped=stopped
                )
        except RepositoryConfigError:
            # The runner refuses it, with the events of a refused run.
            return None
        except TooMuchMemoryError:
            # The run pod has the memory. Its runner refuses the run if there are lockfiles.
            return None
        packages = PackagesId(f"pkg-{secrets.token_hex(8)}")
        try:
            self._handover.place_lockfiles(packages, lockfiles, config.versions)
            self._fetch(packages, request.stopped)
        except OSError as error:
            self._remove_workspace(packages)
            raise BackendError(f"cannot store the run's lockfiles: {error}") from error
        except BaseException:
            self._remove_workspace(packages)
            raise
        return packages

    def _fetch(self, packages: PackagesId, stopped: threading.Event) -> None:
        """Run the fetch's pod. It is gone afterwards; what it fetched is in the storage."""
        fetch = SandboxId(packages)
        try:
            created = self._call("POST", self._jobs, fetch_job_manifest(self._config, packages))
            if created.status != 201:
                raise BackendError(
                    f"the API server did not create the package fetch: {created.message()}"
                )
            pod = self._ended_pod(fetch, "fetch", time.monotonic() + _FETCH_DEADLINE_S, stopped)
            name = cast(str, cast(dict[str, object], pod["metadata"])["name"])
            result = parse_result(self._log(name, "fetch", _FETCH_LOG))
            if result is None:
                raise BackendError(f"the package fetch ended without a result: {_why(pod)}")
        finally:
            self._destroy_objects(fetch)
        if result.get("error") is not None:
            message = shown(result["error"], _MAX_FETCH_ERROR)
            raise RunRefusedError(RunStatus.PACKAGES_REJECTED, message)
        _LOG.info(
            "%s: %s packages, %s of them from the package cache, in %s s",
            packages,
            *(shown(result.get(name), 20) for name in ("packages", "from_cache", "seconds")),
        )

    def remove_packages(self, packages: PackagesId) -> None:
        # Now and not before the run, which would wait for it.
        self._handover.keep_packages(packages)
        self._remove_workspace(packages)

    # --- Kubernetes -------------------------------------------------------------------

    def _limit_ms(self, request: RunRequest) -> int:
        return max(1, int((request.time_limit_s or self.wall_clock_limit_s) * 1000))

    def _get(self, sandbox: SandboxId) -> _Sandbox:
        with self._lock:
            box = self._sandboxes.get(sandbox)
        if box is None:
            raise SandboxGoneError(f"sandbox {sandbox} does not exist")
        return box

    def _expect_deleted(self, answer: Answer, sandbox: SandboxId) -> None:
        if answer.status not in (200, 202, 404):
            raise BackendError(
                f"the API server did not delete sandbox {sandbox}: {answer.message()}"
            )

    def _items(self, path: str, sandbox: SandboxId | None) -> list[dict[str, object]]:
        answer = self._call("GET", path, query=self._selector(sandbox))
        if answer.status != 200:
            raise BackendError(f"the API server did not list {path}: {answer.message()}")
        return cast(list[dict[str, object]], answer.json().get("items") or [])

    def _listed(self, sandbox: SandboxId | None = None) -> set[SandboxId]:
        found: set[SandboxId] = set()
        for path in (self._jobs, self._pods):
            for item in self._items(path, sandbox):
                labels = cast(
                    dict[str, str], cast(dict[str, object], item["metadata"]).get("labels") or {}
                )
                if LABEL_SANDBOX in labels:
                    found.add(SandboxId(labels[LABEL_SANDBOX]))
        return found

    def _pod(self, sandbox: SandboxId) -> dict[str, object] | None:
        pods = self._items(self._pods, sandbox)
        return pods[0] if pods else None

    def _log(self, pod: str, container: str, limits: Mapping[str, str] | None = None) -> str:
        query = {"container": container, **(limits or {})}
        answer = self._call("GET", f"{self._pods}/{pod}/log", query=query, timeout_s=60.0)
        return answer.body.decode("utf-8", errors="replace") if answer.status == 200 else ""


def _statuses(pod: dict[str, object], key: str) -> list[dict[str, object]]:
    status = cast(dict[str, object], pod.get("status") or {})
    return cast(list[dict[str, object]], status.get(key) or [])


def _terminated(status: dict[str, object]) -> dict[str, object] | None:
    state = cast(dict[str, object], status.get("state") or {})
    terminated = state.get("terminated")
    return cast(dict[str, object], terminated) if isinstance(terminated, dict) else None


def _container_ended(pod: dict[str, object], name: str) -> bool:
    return any(
        s.get("name") == name and _terminated(s) is not None
        for s in _statuses(pod, "containerStatuses")
    )


def _container_runs(pod: dict[str, object], name: str) -> bool:
    return any(
        s.get("name") == name and "running" in cast(dict[str, object], s.get("state") or {})
        for s in _statuses(pod, "containerStatuses")
    )


def _init_failed(pod: dict[str, object]) -> bool:
    for status in _statuses(pod, "initContainerStatuses"):
        terminated = _terminated(status)
        if terminated is not None and terminated.get("exitCode") not in (0, None):
            return True
    return cast(dict[str, object], pod.get("status") or {}).get("phase") == "Failed"


def _unschedulable(pod: dict[str, object]) -> str | None:
    for condition in cast(
        list[dict[str, object]],
        cast(dict[str, object], pod.get("status") or {}).get("conditions") or [],
    ):
        if (
            condition.get("type") == "PodScheduled"
            and condition.get("status") == "False"
            and condition.get("reason") == "Unschedulable"
        ):
            return str(condition.get("message") or "unschedulable")
    return None


#: Waiting reasons a container does not recover from by waiting.
_STUCK = frozenset(
    {
        "CreateContainerConfigError",
        "CreateContainerError",
        "ErrImageNeverPull",
        "ErrImagePull",
        "ImagePullBackOff",
        "InvalidImageName",
    }
)


def stuck_container(pod: dict[str, object]) -> str | None:
    """Why a container of the pod cannot start, if it waits for a reason that lasts."""
    for key in ("initContainerStatuses", "containerStatuses"):
        for status in _statuses(pod, key):
            state = cast(dict[str, object], status.get("state") or {})
            waiting = state.get("waiting")
            if isinstance(waiting, dict):
                reason = cast(dict[str, object], waiting).get("reason")
                if reason in _STUCK:
                    message = cast(dict[str, object], waiting).get("message") or ""
                    return f"{status.get('name')}: {reason} {message}".strip()
    return None


def _job_conditions(job: Answer) -> list[dict[str, object]]:
    status = cast(dict[str, object], job.json().get("status") or {})
    return cast(list[dict[str, object]], status.get("conditions") or [])


def _job_failed(job: Answer) -> bool:
    return any(
        c.get("type") == "Failed" and c.get("status") == "True" for c in _job_conditions(job)
    )


def _job_reason(job: Answer) -> str:
    reasons = [f"{c.get('reason')}: {c.get('message')}" for c in _job_conditions(job)]
    return "; ".join(reasons) or "no reason given"


def _why(pod: dict[str, object]) -> str:
    """The termination messages of the pod's containers, e.g. the gate's."""
    reasons: list[str] = []
    for key in ("initContainerStatuses", "containerStatuses"):
        for status in _statuses(pod, key):
            terminated = _terminated(status)
            if terminated is not None and terminated.get("exitCode") not in (0, None):
                detail = terminated.get("message") or terminated.get("reason") or ""
                reasons.append(
                    f"{status.get('name')} exited {terminated.get('exitCode')} {detail}".strip()
                )
    return "; ".join(reasons) or "the runner printed no result"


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
    "fetch_job_manifest",
    "job_manifest",
    "run_input",
]
