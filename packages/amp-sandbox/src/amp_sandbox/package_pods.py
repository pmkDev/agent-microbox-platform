"""The pod that downloads a run's locked packages (ADR-0020), for both modes.

:class:`RunPackages` reads the repository config and the lockfiles it names out of the run's
bundle. With lockfiles, a pod of its own (:class:`PackagePods`, ``amp-microvm-runner fetch``)
downloads the packages into a directory of the hand-over storage.
"""

import logging
import secrets
import threading
import time
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from typing import cast

from amp_sandbox.backend import (
    BackendError,
    PackagesId,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxId,
)
from amp_sandbox.handover import (
    LOCKFILES_SUBDIR,
    PACKAGE_CACHE_NAME,
    PACKAGES_SUBDIR,
    HandoverStorage,
)
from amp_sandbox.jobs import LABEL_OWNER, LABEL_SANDBOX, Jobs, pod_security, restricted, why
from amp_sandbox.lockfiles import MAX_LOCKFILES_BYTES, shown
from amp_sandbox.microvm_runner import parse_result
from amp_sandbox.package_fetch import CACHE_DIR, LOCKFILES_DIR, MAX_FETCH_SECONDS, PACKAGES_DIR
from amp_sandbox.repository_config import (
    RepositoryConfigError,
    read_lockfiles,
    read_repository_config,
)
from amp_sandbox.workspace import TooMuchMemoryError, start_commit_objects, workspace_bundle

_LOG = logging.getLogger(__name__)

#: The pods of the package fetch; one NetworkPolicy of amp-base is theirs alone.
FETCH_POD_NAME = "amp-package-fetch"
#: The pod's start, its gate and the downloads.
_FETCH_DEADLINE_S = MAX_FETCH_SECONDS + 300
_MAX_FETCH_ERROR = 4000
#: What the service reads of a fetch's log: the result is its last line. More could only come from
#: a fetch that was taken over, and would fill the service's memory.
_FETCH_LOG = {"tailLines": "20", "limitBytes": str(64 * 1024)}


class PackagePodConfigError(ValueError):
    """The configuration of the package fetch's pods cannot be used."""


@dataclass(frozen=True)
class PackagePodConfig:
    """How the pods of the package fetch are made."""

    namespace: str
    image: str
    """An image with this package in it, and so ``amp-microvm-runner``."""
    uid: int
    policy_canary: str
    handover_claim: str = "amp-handover"
    image_pull_policy: str = "Never"
    owner: str = "amp-sandbox-service"
    apparmor: bool = True
    """Whether the node's kernel has AppArmor. Without it no pod that asks for it starts."""

    @classmethod
    def from_toml(cls, text: str) -> "PackagePodConfig":
        """Lite mode's, which the amp-sandbox-service chart renders."""
        try:
            document = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise PackagePodConfigError(f"not TOML: {error}") from error
        types: dict[str, type] = {"uid": int, "apparmor": bool}
        known = {field.name: types.get(field.name, str) for field in fields(cls)}
        if unknown := sorted(document.keys() - known.keys()):
            raise PackagePodConfigError(f"unknown keys: {unknown}")
        required = {field.name for field in fields(cls) if field.default is MISSING}
        if missing := sorted(required - document.keys()):
            raise PackagePodConfigError(f"missing keys: {missing}")
        for name, value in document.items():
            if type(value) is not known[name] or value == "":
                raise PackagePodConfigError(f"{name} must be {_KINDS[known[name]]}")
        if document["uid"] < 1:
            raise PackagePodConfigError("uid must be above 0: the pods do not run as root")
        return cls(**document)


_KINDS = {str: "text", int: "a whole number", bool: "true or false"}


def gate(config: PackagePodConfig) -> dict[str, object]:
    """The first container of every pod: whatever follows starts behind the NetworkPolicy."""
    return {
        "name": "gate",
        "image": config.image,
        "imagePullPolicy": config.image_pull_policy,
        "command": ["amp-microvm-runner", "gate", f"--canary={config.policy_canary}"],
        "securityContext": restricted(),
        "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "64Mi"}},
    }


def fetch_job_manifest(config: PackagePodConfig, packages: PackagesId) -> dict[str, object]:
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
        "image": config.image,
        "imagePullPolicy": config.image_pull_policy,
        "command": ["amp-microvm-runner", "fetch"],
        "securityContext": restricted(),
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
        "securityContext": pod_security(config.uid, apparmor=config.apparmor),
        "initContainers": [gate(config)],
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


class PackagePods:
    """Runs the pod of a fetch and returns its result."""

    def __init__(self, jobs: Jobs, config: PackagePodConfig) -> None:
        self._jobs = jobs
        self._config = config

    def __call__(self, packages: PackagesId, stopped: threading.Event) -> Mapping[str, object]:
        """What :func:`amp_sandbox.package_fetch.run_fetch` answered in the pod, which is gone
        afterwards; what it fetched is in the storage."""
        fetch = SandboxId(packages)
        try:
            job = fetch_job_manifest(self._config, packages)
            created = self._jobs.call("POST", self._jobs.jobs, job)
            if created.status != 201:
                raise BackendError(
                    f"the API server did not create the package fetch: {created.message()}"
                )
            deadline = time.monotonic() + _FETCH_DEADLINE_S
            pod = self._jobs.ended_pod(fetch, "fetch", deadline, stopped)
            name = cast(str, cast(dict[str, object], pod["metadata"])["name"])
            result = parse_result(self._jobs.log(name, "fetch", _FETCH_LOG))
            if result is None:
                raise BackendError(f"the package fetch ended without a result: {why(pod)}")
            return result
        finally:
            self._jobs.destroy(fetch)

    def clear(self) -> None:
        """Deletes the pods that a service which crashed left behind."""
        for fetch in self._jobs.listed():
            self._jobs.destroy(fetch)


class RunPackages:
    """The locked packages of runs, in the hand-over storage. ``fetch`` downloads them there."""

    def __init__(
        self,
        *,
        fetch: Callable[[PackagesId, threading.Event], Mapping[str, object]],
        handover: HandoverStorage,
        max_bundle_bytes: int,
    ) -> None:
        self._fetch = fetch
        self._handover = handover
        self._max_bundle_bytes = max_bundle_bytes

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        """As :meth:`amp_sandbox.backend.SandboxBackend.fetch_packages`."""
        commit, stopped = request.base_commit, request.stopped
        try:
            with (
                workspace_bundle(request, self._max_bundle_bytes) as bundle,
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
            # The backend refuses it when the box starts, with the reason.
            return None
        except TooMuchMemoryError:
            # Full mode's run pod has the memory; without it, the backend refuses the run.
            return None
        packages = PackagesId(f"pkg-{secrets.token_hex(8)}")
        try:
            self._handover.place_lockfiles(packages, lockfiles, config.versions)
            result = self._fetch(packages, stopped)
            if result.get("error") is not None:
                message = shown(result["error"], _MAX_FETCH_ERROR)
                raise RunRefusedError(RunStatus.PACKAGES_REJECTED, message)
        except OSError as error:
            self._remove(packages)
            raise BackendError(f"cannot store the run's lockfiles: {error}") from error
        except BaseException:
            self._remove(packages)
            raise
        _LOG.info(
            "%s: %s packages, %s of them from the package cache, in %s s",
            packages,
            *(shown(result.get(name), 20) for name in ("packages", "from_cache", "seconds")),
        )
        return packages

    def directory(self, packages: PackagesId) -> Path:
        """Where what was fetched is, for this process to read."""
        return self._handover.fetched(packages)

    def remove_packages(self, packages: PackagesId) -> None:
        """Deletes them from the run's place, after the package cache has taken them over."""
        # Now and not before the run, which would wait for it.
        self._handover.keep_packages(packages)
        self._remove(packages)

    def _remove(self, packages: PackagesId) -> None:
        try:
            self._handover.remove(packages)
        except OSError as error:
            raise BackendError(f"cannot delete the packages of {packages}: {error}") from error
