"""The container backend: SandboxBackend over the lite-mode Worker (``workers/sandbox``).

Each sandbox is one Cloudflare Sandbox SDK 1.0 container, started and driven by the
Worker; this class only speaks the Worker's HTTP API (docs/container-backend.md):

- ``start`` sends the base commit as a git bundle with the run, the caller's or one made
  here, on the driving side (:mod:`amp_sandbox.workspace`); the container has no network to
  fetch it. A base commit the repository does not have fails here, before any sandbox
  exists. What the commit's repository config asks for goes along (toolchains and limits);
  one that names lockfiles is refused, because lite mode has no packages, and a run must not
  go on as if it had. A request with a patch gets a check box: the start commit with the patch
  and its checks, without a model.
- ``exec`` blocks until the agent exits or the wall-clock limit ends it.
- ``collect`` returns the patch, the event file the Worker wrote (its outbound handlers
  record every denial) and the run summary.
- ``stop`` ends the task; the outputs of a stopped sandbox are there until ``destroy``.
- ``destroy`` is idempotent; ``live`` lists the Worker's sandboxes.

Locally the Worker passes every model call to the PII service with a token of its own
(ADR-0014) and reports the PII service's detection counts with the outputs (``pii``); in
the live demo it holds the model credential, a Cloudflare secret. This class holds
neither; it holds only the token that authorizes it to the Worker.
"""

import base64
import dataclasses
import json
import shlex
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from amp_sandbox.backend import (
    BackendError,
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
from amp_sandbox.checks import BoxedChecks, check_seconds
from amp_sandbox.repository_config import (
    MICROBOX_POLICY,
    RepositoryConfig,
    RepositoryConfigError,
    check_limits,
    read_microbox_policy,
    read_repository_config,
    with_microbox_policy,
)
from amp_sandbox.workspace import TooMuchMemoryError, start_commit_objects, workspace_bundle

#: The highest limits a repository can set, as in full mode with the chart's values.
MAX_LIMITS: Mapping[str, int] = {"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408}
#: How the Worker names what it refuses a start for, and how the run ends then.
_REFUSALS = {
    "repository_config": RunStatus.POLICY_REJECTED,
    "toolchain": RunStatus.TOOLCHAIN_REJECTED,
}

#: How much longer than the wall-clock limit ``exec`` waits for the Worker's answer.
_EXEC_GRACE_S = 120.0
#: How much of the bundle is encoded at a time: a multiple of three, so that the pieces'
#: base64 is the whole's.
_ENCODED_PIECE = 3 * 256 * 1024


@dataclass(frozen=True)
class _Started:
    limit_s: float
    config: RepositoryConfig
    #: Set in a check box.
    checks: BoxedChecks | None


class ContainerBackend:
    """A SandboxBackend whose sandboxes are the Worker's containers."""

    #: Containers have no kernel of their own, whose audit subsystem a recorder could read.
    why_no_process_recorder = (
        "process starts are not recorded in lite mode, because its containers share this"
        " machine's kernel: this log has the agent's tool calls, not the programs they started"
    )
    #: The Worker's own limit (workers/sandbox/src/protocol.ts, MAX_BUNDLE_BYTES).
    max_bundle_bytes = 32 * 1024 * 1024

    def __init__(
        self,
        *,
        worker_url: str,
        api_token: str,
        wall_clock_limit_s: float,
        request_timeout_s: float = 300.0,
        scratch: Path | None = None,
    ) -> None:
        """``scratch`` is a directory for git's data of a start commit while it is read; the
        system's temporary one without it."""
        if not worker_url.startswith(("http://", "https://")):
            raise ValueError("worker_url must be an http(s) URL")
        self._url = worker_url.rstrip("/")
        self._token = api_token
        self.wall_clock_limit_s = wall_clock_limit_s
        self._started: dict[SandboxId, _Started] = {}
        self._scratch = scratch
        self._timeout_s = request_timeout_s

    def start(self, request: RunRequest) -> SandboxId:
        limit_s = request.time_limit_s or self.wall_clock_limit_s
        with workspace_bundle(request, self.max_bundle_bytes) as bundle:
            try:
                config = self._config(bundle, request.base_commit, request.stopped)
            except RepositoryConfigError as error:
                raise RunRefusedError(RunStatus.POLICY_REJECTED, str(error)) from error
            checks = None
            if request.patch is not None:
                if config is None:
                    raise BackendError("the start commit's checks cannot be read again")
                checks = BoxedChecks(config.checks)
            fields = self._fields(request, config, checks, limit_s)
            status, data = self._call("POST", "/v1/sandboxes", _StartBody(fields, bundle))
        refused = _REFUSALS.get(str(_error(data))) if status == 422 else None
        if refused is not None:
            raise RunRefusedError(refused, _detail(data) or refused.label)
        if status != 201:
            raise BackendError(f"the Worker did not start a sandbox: {_message(status, data)}")
        sandbox = SandboxId(_field(data, "sandbox", str))
        self._started[sandbox] = _Started(limit_s, config or RepositoryConfig(), checks)
        return sandbox

    def _config(
        self, bundle: Path, commit: str, stopped: threading.Event
    ) -> RepositoryConfig | None:
        """What the start commit says about its run. None when this process has not the memory to
        read it: the sandbox then refuses the run if there is a config."""
        try:
            with start_commit_objects(
                bundle, commit, parent=self._scratch, stopped=stopped
            ) as git_dir:
                policy = read_microbox_policy(git_dir, commit)
                config = read_repository_config(git_dir, commit) or RepositoryConfig()
                if policy.sets_limits and config.limits:
                    raise RepositoryConfigError(
                        f"{MICROBOX_POLICY} sets limits too; keep them in one of the two files"
                    )
                if policy.sets_wall_clock:
                    raise RepositoryConfigError(
                        "`limits.wall_clock` does not hold in lite mode: give the run a time"
                        " limit when you start it (amp run --time-limit), and remove it",
                        MICROBOX_POLICY,
                    )
                check_limits(config, MAX_LIMITS)
                config = with_microbox_policy(config, git_dir, commit, MAX_LIMITS)
        except TooMuchMemoryError:
            return None
        if config.lockfiles:
            raise RepositoryConfigError(
                "`lockfiles`: lite mode fetches no packages yet: start the run in full mode"
            )
        return config

    def _fields(
        self,
        request: RunRequest,
        config: RepositoryConfig | None,
        checks: BoxedChecks | None,
        limit_s: float,
    ) -> dict[str, object]:
        """The body that starts the sandbox, without the bundle."""
        task, check = request.task, None
        if checks is not None and config is not None:
            task = shlex.join(checks.script(check_seconds(limit_s)))
            check = {
                "patch": base64.b64encode(request.patch or b"").decode(),
                "directory": checks.directory,
                "commands": [entry.command for entry in config.checks],
            }
        box = None
        if config is not None:
            box = {
                "toolchains": [dataclasses.asdict(toolchain) for toolchain in config.toolchains],
                "limits": [dataclasses.asdict(limit) for limit in config.limits],
            }
        return {
            "run_id": request.run_id,
            "base_commit": request.base_commit,
            "task": task,
            "config": box,
            "check": check,
            "agent": {
                "name": request.agent.name,
                "image": request.agent.image,
                "profiles": list(request.agent.profiles),
                "model": request.agent.model,
            },
        }

    def exec(self, sandbox: SandboxId) -> ExecResult:
        started = self._started.get(sandbox)
        limit_s = self.wall_clock_limit_s if started is None else started.limit_s
        status, data = self._call(
            "POST",
            f"/v1/sandboxes/{sandbox}/exec",
            {"wall_clock_limit_ms": max(1, int(limit_s * 1000))},
            timeout_s=limit_s + _EXEC_GRACE_S,
        )
        self._raise_for(status, data, sandbox)
        exit_code = cast(dict[str, object], data).get("exit_code")
        if exit_code is not None and type(exit_code) is not int:
            raise BackendError("the Worker answered exec without an integer exit_code")
        return ExecResult(exit_code=exit_code, limit_reached=_field(data, "limit_reached", bool))

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        status, data = self._call("GET", f"/v1/sandboxes/{sandbox}/outputs")
        self._raise_for(status, data, sandbox)
        summary = _summary(_mapping(data, "summary"))
        try:
            patch = base64.b64decode(_field(data, "patch", str), validate=True)
        except ValueError as error:
            raise BackendError("the Worker's patch is not base64") from error
        events = _field(data, "events", str).encode()
        started = self._started.get(sandbox)
        if started is None:
            return RunOutputs(patch=patch, events=events, summary=summary, pii=_pii(data))
        results = ()
        if started.checks is not None and summary.status is RunStatus.SUCCEEDED:
            try:
                report = base64.b64decode(_field(data, "report", str), validate=True)
            except ValueError as error:
                raise BackendError("the Worker's report is not base64") from error
            results = started.checks.results(report)
        return RunOutputs(
            patch=patch,
            events=events,
            summary=summary,
            pii=_pii(data),
            checks=started.config.checks,
            check_results=results,
        )

    def stop(self, sandbox: SandboxId) -> None:
        status, data = self._call("POST", f"/v1/sandboxes/{sandbox}/stop")
        if status != 204:
            self._raise_for(status, data, sandbox)

    def destroy(self, sandbox: SandboxId) -> None:
        self._started.pop(sandbox, None)
        status, data = self._call("DELETE", f"/v1/sandboxes/{sandbox}")
        if status not in (204, 404, 410):
            raise BackendError(f"the Worker did not destroy {sandbox}: {_message(status, data)}")

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        """None: lite mode has no package fetch yet. A repository config with lockfiles is refused
        when the sandbox starts."""
        return None

    def remove_packages(self, packages: PackagesId) -> None:
        """There are none."""

    def live(self) -> frozenset[SandboxId]:
        status, data = self._call("GET", "/v1/sandboxes")
        if status != 200:
            raise BackendError(f"the Worker did not list its sandboxes: {_message(status, data)}")
        sandboxes = cast(list[object], _field(data, "sandboxes", list))
        names = [sandbox for sandbox in sandboxes if isinstance(sandbox, str)]
        if len(names) != len(sandboxes):
            raise BackendError("the Worker listed a sandbox that is not a string")
        return frozenset(SandboxId(name) for name in names)

    def _raise_for(self, status: int, data: object, sandbox: SandboxId) -> None:
        if status == 200:
            return
        if status in (404, 410):
            raise SandboxGoneError(f"sandbox {sandbox} does not exist")
        raise BackendError(f"the Worker refused a request for {sandbox}: {_message(status, data)}")

    def _call(
        self, method: str, path: str, body: object = None, timeout_s: float | None = None
    ) -> tuple[int, object]:
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}
        if isinstance(body, _StartBody):
            data = body
            headers["Content-Length"] = str(body.length)
        else:
            data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(  # noqa: S310 - the URL is checked to be http(s)
            f"{self._url}{path}", data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s or self._timeout_s) as answer:  # noqa: S310
                return answer.status, _json(answer.read())
        except urllib.error.HTTPError as error:
            return error.code, _json(error.read())
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise BackendError(f"the Worker at {self._url} cannot be reached: {error}") from error


class _StartBody:
    """The JSON body that starts a sandbox, with the bundle as base64 in it. It is read and
    encoded piece by piece while it is sent: whole, two large ones would take more memory
    than the sandbox service has."""

    _TAIL = b'"}'

    def __init__(self, fields: Mapping[str, object], bundle: Path) -> None:
        self._head = json.dumps(dict(fields)).encode()[:-1] + b', "workspace_bundle": "'
        self._bundle = bundle
        encoded = 4 * -(-bundle.stat().st_size // 3)
        self.length = len(self._head) + encoded + len(self._TAIL)

    def __iter__(self) -> Iterator[bytes]:
        yield self._head
        with self._bundle.open("rb") as file:
            while piece := file.read(_ENCODED_PIECE):
                yield base64.b64encode(piece)
        yield self._TAIL


def _json(raw: bytes) -> object:
    try:
        return cast(object, json.loads(raw)) if raw else None
    except ValueError:
        return None


def _field[T](data: object, name: str, kind: type[T]) -> T:
    if not isinstance(data, dict):
        raise BackendError("the Worker's answer is not a JSON object")
    value = cast(dict[str, object], data).get(name)
    # bool is an int in Python; an int field must not take true.
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise BackendError(f"the Worker's answer has no valid {name}")
    return value


def _mapping(data: object, name: str) -> dict[str, object]:
    if not isinstance(data, dict):
        raise BackendError("the Worker's answer is not a JSON object")
    value = cast(dict[str, object], data).get(name)
    if not isinstance(value, dict):
        raise BackendError(f"the Worker's answer has no valid {name}")
    return cast(dict[str, object], value)


def _summary(data: dict[str, object]) -> RunSummary:
    status = _field(data, "status", str)
    try:
        run_status = RunStatus[status.upper()]
    except KeyError as error:
        raise BackendError(f"the Worker reported an unknown status {status!r}") from error
    if _field(data, "exit_code", int) != int(run_status):
        raise BackendError("the Worker's exit_code does not match its status")
    error = data.get("error")
    if error is not None and not isinstance(error, str):
        raise BackendError("the Worker's error is not a string")
    denials = _mapping(data, "denials")
    return RunSummary(
        run_id=_field(data, "run_id", str),
        status=run_status,
        error=error,
        duration_ms=_field(data, "duration_ms", int),
        denials=DenialCounts(
            dns=_field(denials, "dns", int),
            tcp=_field(denials, "tcp", int),
            secret_violation=_field(denials, "secret_violation", int),
        ),
    )


def _pii(data: object) -> PiiCounts | None:
    """The run's PII counts the Worker took from the PII service's answers (locally, where
    every model call goes through it), or None for a run without a scanned request."""
    if not isinstance(data, dict) or "pii" not in data:
        return None
    pii = cast(dict[str, object], data)["pii"]
    if not isinstance(pii, dict):
        raise BackendError("the Worker's pii is not an object")
    counts = cast(dict[str, object], pii)
    requests, detections = counts.get("model_requests"), counts.get("detections")
    if type(requests) is not int or type(detections) is not int or requests < 1 or detections < 0:
        raise BackendError("the Worker's pii counts are not a request count and a detection count")
    return PiiCounts(model_requests=requests, detections=detections)


def _error(data: object) -> object:
    return cast(dict[str, object], data).get("error") if isinstance(data, dict) else None


def _detail(data: object) -> str | None:
    if isinstance(data, dict):
        record = cast(dict[str, object], data)
        detail = record.get("message") or record.get("error")
        if isinstance(detail, str):
            return detail
    return None


def _message(status: int, data: object) -> str:
    detail = _detail(data)
    return str(status) if detail is None else f"{status} {detail}"
