"""Kubernetes Jobs of the platform's own pods, for whoever starts one and waits for its result: the
microVM backend (:mod:`amp_sandbox.microvm`) and the package fetch
(:mod:`amp_sandbox.package_pods`)."""

import threading
import time
from collections.abc import Mapping
from typing import cast

from amp_sandbox.backend import BackendError, SandboxGoneError, SandboxId
from amp_sandbox.kubernetes import Answer, KubernetesApi, KubernetesError

LABEL_SANDBOX = "amp.pmkdev.github.io/sandbox"
LABEL_OWNER = "amp.pmkdev.github.io/sandbox-owner"


def input_name(sandbox: SandboxId) -> str:
    return f"{sandbox}-input"


def pod_security(uid: int, *, apparmor: bool = True) -> dict[str, object]:
    return {
        "runAsNonRoot": True,
        "runAsUser": uid,
        "runAsGroup": uid,
        "fsGroup": uid,
        "seccompProfile": {"type": "RuntimeDefault"},
        # A kernel without AppArmor starts no pod that asks for it.
        **({"appArmorProfile": {"type": "RuntimeDefault"}} if apparmor else {}),
    }


def restricted(run_as_user: int | None = None) -> dict[str, object]:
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


class Jobs:
    """The Jobs, pods and ConfigMaps of one owner in one namespace, each named after its sandbox.
    ``needs`` says what a node must have for its pods, for the message when none has."""

    def __init__(
        self,
        api: KubernetesApi,
        *,
        namespace: str,
        owner: str,
        needs: str = "",
        poll_interval_s: float = 1.0,
        unschedulable_timeout_s: float = 60.0,
        destroy_timeout_s: float = 120.0,
    ) -> None:
        self._api = api
        self._namespace = namespace
        self._owner = owner
        self._needs = needs
        self._poll_s = poll_interval_s
        self._unschedulable_s = unschedulable_timeout_s
        self._destroy_timeout_s = destroy_timeout_s

    @property
    def jobs(self) -> str:
        return f"/apis/batch/v1/namespaces/{self._namespace}/jobs"

    @property
    def _pods(self) -> str:
        return f"/api/v1/namespaces/{self._namespace}/pods"

    @property
    def config_maps(self) -> str:
        return f"/api/v1/namespaces/{self._namespace}/configmaps"

    def _selector(self, sandbox: SandboxId | None = None) -> dict[str, str]:
        selector = f"{LABEL_OWNER}={self._owner}"
        if sandbox is not None:
            selector += f",{LABEL_SANDBOX}={sandbox}"
        return {"labelSelector": selector}

    def call(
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

    def ended_pod(
        self, sandbox: SandboxId, container: str, deadline: float, gone: threading.Event
    ) -> dict[str, object]:
        """The sandbox's pod once ``container`` has ended in it, or never will begin."""
        unschedulable_since: float | None = None
        stuck_since: float | None = None
        pod: dict[str, object] | None = None
        while True:
            if gone.is_set():
                raise SandboxGoneError(f"sandbox {sandbox} was destroyed during exec")
            job = self.call("GET", f"{self.jobs}/{sandbox}")
            if job.status == 404:
                raise SandboxGoneError(f"sandbox {sandbox} does not exist")
            pod = self.pod(sandbox)
            if pod is not None:
                if container_ended(pod, container) or _init_failed(pod):
                    break
                if _unschedulable(pod):
                    unschedulable_since = unschedulable_since or time.monotonic()
                    if time.monotonic() - unschedulable_since > self._unschedulable_s:
                        raise BackendError(
                            f"no node can run sandbox {sandbox}: {_unschedulable(pod)}{self._needs}"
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

    def destroy(self, sandbox: SandboxId) -> None:
        gone = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Background"}
        self._expect_deleted(self.call("DELETE", f"{self.jobs}/{sandbox}", gone), sandbox)
        self._expect_deleted(
            self.call(
                "DELETE",
                self._pods,
                {"apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 1},
                query=self._selector(sandbox),
            ),
            sandbox,
        )
        self._expect_deleted(
            self.call("DELETE", f"{self.config_maps}/{input_name(sandbox)}"), sandbox
        )
        deadline = time.monotonic() + self._destroy_timeout_s
        while sandbox in self.listed(sandbox):
            if time.monotonic() > deadline:
                raise BackendError(
                    f"sandbox {sandbox} was not gone within {self._destroy_timeout_s} s"
                )
            time.sleep(0.5)

    def _expect_deleted(self, answer: Answer, sandbox: SandboxId) -> None:
        if answer.status not in (200, 202, 404):
            raise BackendError(
                f"the API server did not delete sandbox {sandbox}: {answer.message()}"
            )

    def _items(self, path: str, sandbox: SandboxId | None) -> list[dict[str, object]]:
        answer = self.call("GET", path, query=self._selector(sandbox))
        if answer.status != 200:
            raise BackendError(f"the API server did not list {path}: {answer.message()}")
        return cast(list[dict[str, object]], answer.json().get("items") or [])

    def listed(self, sandbox: SandboxId | None = None) -> set[SandboxId]:
        found: set[SandboxId] = set()
        for path in (self.jobs, self._pods):
            for item in self._items(path, sandbox):
                labels = cast(
                    dict[str, str], cast(dict[str, object], item["metadata"]).get("labels") or {}
                )
                if LABEL_SANDBOX in labels:
                    found.add(SandboxId(labels[LABEL_SANDBOX]))
        return found

    def pod(self, sandbox: SandboxId) -> dict[str, object] | None:
        pods = self._items(self._pods, sandbox)
        return pods[0] if pods else None

    def log(self, pod: str, container: str, limits: Mapping[str, str] | None = None) -> str:
        query = {"container": container, **(limits or {})}
        answer = self.call("GET", f"{self._pods}/{pod}/log", query=query, timeout_s=60.0)
        return answer.body.decode("utf-8", errors="replace") if answer.status == 200 else ""


def _statuses(pod: dict[str, object], key: str) -> list[dict[str, object]]:
    status = cast(dict[str, object], pod.get("status") or {})
    return cast(list[dict[str, object]], status.get(key) or [])


def _terminated(status: dict[str, object]) -> dict[str, object] | None:
    state = cast(dict[str, object], status.get("state") or {})
    terminated = state.get("terminated")
    return cast(dict[str, object], terminated) if isinstance(terminated, dict) else None


def container_ended(pod: dict[str, object], name: str) -> bool:
    return any(
        s.get("name") == name and _terminated(s) is not None
        for s in _statuses(pod, "containerStatuses")
    )


def container_runs(pod: dict[str, object], name: str) -> bool:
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


def why(pod: dict[str, object]) -> str:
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
