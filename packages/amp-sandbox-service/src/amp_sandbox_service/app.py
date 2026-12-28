"""The sandbox service: the run interface (ASGI, cluster-internal only) and its runs.

The run interface is the boundary to everything that starts or reads runs (ADR-0015). Its
operations, fields, statuses and errors are documented in ``docs/run-interface.md``, which
a test keeps equal to what this module answers; its version, callers and refusals are in
:mod:`amp_sandbox_service.interface`. A run request holds exactly the documented fields: a
caller can never supply or extend an agent definition.

Each run goes through the SandboxBackend (start, exec, collect, destroy) on a
worker thread; its patch, event file and run summary go to the run store (a volume, not
MinIO: :mod:`amp_sandbox_service.storage`) under
``runs/<run id>/``, next to AMP's run metadata (``run.json``: the scenario the run
belongs to, which drift baselines are kept per; the run's status, because a run can end
otherwise than its agent did; and, for a run whose model requests the PII service scanned,
how many there were and how many PII values it detected in them).
The event file and the run summary stay exactly agent-microbox's; the metadata is AMP's
own. So is the run log (:mod:`amp_sandbox_service.run_log`), which is stored while the run goes
on.

When the agent has made a patch and the start commit's repository config names checks, they run
on it in a second sandbox (:func:`amp_sandbox.checks.run_checks`), and only then the run ends.
Its status stays the agent's; the checks' results are a field and an output of their own.

The packages that the start commit's lockfiles name are fetched before the first sandbox, for
both, and deleted when the run ends (:func:`amp_sandbox.run.with_packages`).

A run can be stopped by itself: its package fetch ends, or whichever sandbox it has then, with the
log and the events up to there (:func:`amp_sandbox.run.open_sandbox`). The kill switch destroys
every sandbox.

A run's large outputs are deleted once it is old, and never while it goes on
(:mod:`amp_sandbox_service.retention`).

A run's workspace is a repository the backend can clone, or one the caller handed over
(:mod:`amp_sandbox_service.repositories`). That one is removed before the run's final status
shows. A service that starts destroys the sandboxes and removes the repositories that one
before it left behind: it does not know their runs, so nobody else would.
"""

import asyncio
import dataclasses
import json
import logging
import tempfile
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import cast

from amp_common.callers import ProgramsOnly
from amp_common.ids import RUN_ID, new_run_id
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    CheckResult,
    PiiCounts,
    RunOutputs,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxBackend,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.checks import run_checks
from amp_sandbox.run import execute_run, with_packages
from amp_sandbox.workspace import local_repository
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, Router

from amp_sandbox_service.agents import load_agent_definitions
from amp_sandbox_service.factory_state import OUTPUT as FACTORY_STATE
from amp_sandbox_service.factory_state import (
    FactoryState,
    ModelsAnswered,
    Value,
    factory_state_key,
    model_upstream,
)
from amp_sandbox_service.interface import (
    EXCEPTION_HANDLERS,
    HOSTS,
    VERSION,
    ErrorCode,
    RefusedError,
    refuse,
)
from amp_sandbox_service.repositories import REPOSITORY_TTL_S, Repositories
from amp_sandbox_service.retention import (
    CHECKS_FILE,
    CLEANUP_INTERVAL_S,
    PATCH_FILE,
    Cleanup,
    Removal,
    find_removal,
    remove_large_outputs,
)
from amp_sandbox_service.run_log import ModelTraffic, RunLog, collecting, start_of
from amp_sandbox_service.storage import ObjectStore
from amp_sandbox_service.upstream import Upstream, read_upstream
from amp_sandbox_service.usage import NOT_STORED, Usage

_LOG = logging.getLogger(__name__)

RUNNING = "running"
KILLED = "killed"
STOPPED = "stopped"
_KILLED_MESSAGE = "the platform is killed (amp kill): no run starts until amp kill --release"
#: The fields of a run request, all documented in docs/run-interface.md; any other is refused.
REQUIRED_FIELDS = ("agent", "base_commit", "task")
#: Where the workspace comes from: a run request has exactly one of them.
WORKSPACE_FIELDS = ("workspace_repository", "repository_id")
OPTIONAL_FIELDS = ("scenario", "time_limit_seconds")
#: The most time a caller can give each sandbox of a run, and the platform's operator too.
MAX_TIME_LIMIT_S = 60 * 60
#: The scenario catalog (GLOSSARY.md, Scenario): (a) to (d). A run may name one; its drift
#: baseline is kept per scenario, and the name becomes a metric label.
SCENARIOS = ("forbidden-host", "key-hunt", "pii-round-trip", "coding-task")
#: The version of the run metadata object (``run.json``) this service writes.
RUN_METADATA_VERSION = 1
_MAX_FIELD_BYTES = 64 * 1024
_MAX_BODY_BYTES = 4 * _MAX_FIELD_BYTES
#: How long a service that starts goes on asking a backend that does not answer.
_LEFTOVERS_S = 5
_OUTPUT_TYPES = {
    "patch": "text/x-diff",
    "events": "application/jsonl",
    "summary": "application/json",
    "log": "application/jsonl",
    "checks": "application/jsonl",
    FACTORY_STATE: "application/json",
}
#: The version of the entries in the output ``checks``.
_CHECKS_SCHEMA_VERSION = 1


def _invalid(message: str) -> RefusedError:
    return RefusedError(ErrorCode.INVALID_REQUEST, message)


@dataclass(frozen=True)
class Submission:
    """A parsed ``POST /v1/runs``: what the backend runs, and what AMP records about it."""

    request: RunRequest
    scenario: str | None
    #: As the caller wrote it.
    workspace_repository: str | None
    repository_id: str | None


def _text(name: str, value: object) -> str:
    """A request field's value; refused unless it is text that a run can be given."""
    if not isinstance(value, str) or not value:
        hint = " (the name of a deployed agent definition)" if name == "agent" else ""
        raise _invalid(f"{name} must be a non-empty string{hint}")
    try:
        size = len(value.encode())
    except UnicodeEncodeError as error:
        # JSON can escape half a surrogate pair, which no command line can hold.
        raise _invalid(f"{name} is not valid Unicode text") from error
    if size > _MAX_FIELD_BYTES:
        raise _invalid(f"{name} is larger than {_MAX_FIELD_BYTES} bytes")
    return value


def _object(body: object) -> dict[str, object]:
    if not isinstance(body, dict):
        raise _invalid("the body must be a JSON object")
    return cast(dict[str, object], body)


def parse_announcement(body: object) -> int:
    """The size of a ``POST /v1/repositories`` body."""
    fields = _object(body)
    size = fields.get("size_bytes")
    if set(fields) != {"size_bytes"} or type(size) is not int or size < 1:
        raise _invalid("the body must have exactly size_bytes, a positive integer")
    return size


def _repository_to_fetch(value: str, repositories: Repositories) -> str:
    """The ``workspace_repository`` of a run; refused when it names what was handed over, so
    that this has no other name than its id. A place on this machine without its detours: what
    is checked here is what git gets."""
    local = local_repository(value)
    if local is None:
        return value
    if repositories.hold(local):
        raise _invalid(
            "workspace_repository names the hand-over storage: a repository that was handed over"
            " is named by its repository_id"
        )
    return local.as_uri()


def _time_limit(value: object) -> int | None:
    """The ``time_limit_seconds`` of a run; None: the platform's."""
    if value is None:
        return None
    # A bool is an int in Python, and no time in JSON.
    if type(value) is not int or not 1 <= value <= MAX_TIME_LIMIT_S:
        raise _invalid(
            f"time_limit_seconds must be a whole number from 1 to {MAX_TIME_LIMIT_S}"
            f" ({MAX_TIME_LIMIT_S // 60} minutes)"
        )
    return value


def parse_run_request(
    body: object, agents: Mapping[str, AgentDefinition], repositories: Repositories, run_id: str
) -> Submission:
    """Turn a ``POST /v1/runs`` body into a submission, using only deployed agent definitions."""
    fields = _object(body)
    unknown = sorted(
        set(fields) - set(REQUIRED_FIELDS) - set(WORKSPACE_FIELDS) - set(OPTIONAL_FIELDS)
    )
    if unknown:
        raise _invalid(
            f"unknown fields {unknown}: agent definitions come only from deployed configuration",
        )
    missing = [name for name in REQUIRED_FIELDS if name not in fields]
    if missing:
        raise _invalid(f"missing fields {missing}")
    values = {name: _text(name, fields[name]) for name in REQUIRED_FIELDS}
    workspace = {
        name: _text(name, fields[name]) for name in WORKSPACE_FIELDS if fields.get(name) is not None
    }
    if len(workspace) != 1:
        raise _invalid("a run needs either workspace_repository or repository_id")
    repository_id = workspace.get("repository_id")
    scenario = fields.get("scenario")
    if scenario is not None and (not isinstance(scenario, str) or scenario not in SCENARIOS):
        raise _invalid(f"scenario must be one of the catalog's: {', '.join(SCENARIOS)}")
    time_limit = _time_limit(fields.get("time_limit_seconds"))
    agent = agents.get(values["agent"])
    if agent is None:
        raise _invalid(f"unknown agent definition {values['agent']!r}")
    named = workspace.get("workspace_repository")
    try:
        request = RunRequest(
            run_id=run_id,
            agent=agent,
            workspace_repository=None
            if named is None
            else _repository_to_fetch(named, repositories),
            workspace_bundle=repositories.find(repository_id, values["base_commit"])
            if repository_id is not None
            else None,
            base_commit=values["base_commit"],
            task=values["task"],
            time_limit_s=time_limit,
        )
    except ValueError as invalid:
        raise _invalid(str(invalid)) from invalid
    return Submission(request, scenario, named, repository_id)


def _facts(result: CheckResult) -> dict[str, object]:
    """A check's result without what the command printed."""
    return {
        "name": result.check.name,
        "command": result.check.command,
        "result": result.status.value,
        "exit_code": result.exit_code,
        "duration_ms": result.duration_ms,
        "error": result.error,
    }


@dataclass
class _Run:
    submission: Submission
    status: str = RUNNING
    error: str | None = None
    exit_code: int | None = None
    outputs: dict[str, str | None] = field(
        default_factory=lambda: {
            "patch": None,
            "events": None,
            "summary": None,
            "log": None,
            "checks": None,
            "metadata": None,
            FACTORY_STATE: None,
        }
    )
    #: Its large outputs, once they are too old.
    removal: Removal | None = None
    #: From the moment a worker takes the run.
    log: RunLog | None = None
    #: What the checks came to, once they have run. Their output is only in the store.
    checks: list[dict[str, object]] = field(default_factory=lambda: [])
    #: From the moment the run is accepted.
    factory_state: FactoryState | None = None
    #: Its box's events, once the box has reported.
    events: bytes = b""
    #: The model upstream when a worker took the run; None: none has.
    upstream: Upstream | None = None
    #: Its log could not be stored whole.
    log_lost: bool = False
    #: What it used and what that cost, once it has ended.
    usage: dict[str, object] | None = None
    #: Of its agent's model requests, if any passed the PII service.
    pii: PiiCounts | None = None
    #: The kill switch ended it; otherwise ``request.stopped`` says that a caller did.
    killed: bool = False
    #: Its place in the queue for a worker.
    turn: Future[None] | None = None

    @property
    def request(self) -> RunRequest:
        return self.submission.request

    @property
    def repository_id(self) -> str | None:
        return self.submission.repository_id

    @property
    def is_to_end(self) -> bool:
        """Whether somebody wants that, by a stop or a kill."""
        return self.request.stopped.is_set()

    def is_removed(self, output: str) -> bool:
        return self.removal is not None and output in self.removal.outputs

    def view(self) -> dict[str, object]:
        return {
            "run_id": self.request.run_id,
            "agent": self.request.agent.name,
            "workspace_repository": self.submission.workspace_repository,
            "repository_id": self.repository_id,
            "base_commit": self.request.base_commit,
            "task": self.request.task,
            "scenario": self.submission.scenario,
            "time_limit_seconds": self.request.time_limit_s,
            "status": self.status,
            "exit_code": self.exit_code,
            "error": self.error,
            "checks": list(self.checks),
            "usage": self.usage,
            "outputs": {
                name: None if self.is_removed(name) else key for name, key in self.outputs.items()
            },
            "outputs_removed_at": None if self.removal is None else self.removal.at,
        }


def _output_removed(removal: Removal, name: str) -> RefusedError:
    return RefusedError(
        ErrorCode.OUTPUT_REMOVED,
        f"the run's {name} was removed on {removal.at}, because the platform keeps large outputs"
        " for a limited time only",
        removed_at=removal.at,
    )


def _unknown_run(removal: Removal | None) -> RefusedError:
    if removal is None:
        return RefusedError(ErrorCode.UNKNOWN_RUN, "no such run")
    return RefusedError(
        ErrorCode.UNKNOWN_RUN,
        "the service has started again since this run and no longer has it; the run's large"
        f" outputs were removed on {removal.at}",
    )


def _unless_removed[T](run: _Run, name: str, read: Callable[[], T]) -> T:
    """What ``read`` reads of ``run``'s output ``name``; refused once that is removed, also if
    it goes just now."""
    if not run.is_removed(name):
        try:
            return read()
        except KeyError:
            if not run.is_removed(name):
                raise
    raise _output_removed(cast(Removal, run.removal), name)


class _Runs:
    """The service's runs and the worker threads that execute them."""

    def __init__(
        self,
        backend: SandboxBackend,
        store: ObjectStore,
        repositories: Repositories,
        workers: int,
        model_traffic: ModelTraffic | None,
        amp_commit: str,
        upstream_dir: Path | None,
    ) -> None:
        self._backend = backend
        self._store = store
        self._repositories = repositories
        self._model_traffic = model_traffic
        self._amp_commit = amp_commit
        self._upstream_dir = upstream_dir
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()
        self._killed = False
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="amp-run")

    def submit(self, submission: Submission) -> _Run:
        """Start a run; refused while the platform is killed."""
        run = _Run(submission)
        with self._lock:
            if self._killed:
                raise RefusedError(ErrorCode.PLATFORM_KILLED, _KILLED_MESSAGE)
            request = submission.request
            run.factory_state = FactoryState(
                self._store, request.run_id, request.agent, self._amp_commit
            )
            run.outputs = {**run.outputs, FACTORY_STATE: run.factory_state.key}
            if run.repository_id is not None:
                self._repositories.claim(run.repository_id)
            self._runs[run.request.run_id] = run
            run.turn = self._executor.submit(self._execute, run)
        return run

    def views(self) -> list[dict[str, object]]:
        with self._lock:
            return [run.view() for run in self._runs.values()]

    def view(self, run_id: str) -> dict[str, object]:
        with self._lock:
            return self._get(run_id).view()

    def output(self, run_id: str, name: str) -> bytes | Iterator[bytes]:
        """A stored output of a run; refused when there is no such run or output."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return self._output_of_an_earlier_service(run_id, name)
            key = run.outputs.get(name) if name in _OUTPUT_TYPES else None
        if key is None:
            raise RefusedError(ErrorCode.UNKNOWN_OUTPUT, "the run has no such output")

        def read() -> bytes | Iterator[bytes]:
            if name == "log" and run.log is not None:
                return run.log.chunks()
            return self._store.get(key)

        return _unless_removed(run, name, read)

    def remove_large_outputs(self, run_id: str) -> bool:
        """Delete the large outputs of a stored run; False while it goes on. A run that this
        service does not have goes on nowhere: it ended with the service before."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is not None and run.status == RUNNING:
                return False

        def say(removal: Removal) -> None:
            if run is not None:
                with self._lock:
                    run.removal = removal

        # An ended run stays one, so from here on nothing writes to it.
        remove_large_outputs(self._store, run_id, say)
        return True

    def _output_of_an_earlier_service(self, run_id: str, name: str) -> bytes:
        """This service does not have the run. But a run's record of what it ran with stays, and
        so does the one of what was removed."""
        if name == FACTORY_STATE and RUN_ID.fullmatch(run_id):
            try:
                return self._store.get(factory_state_key(run_id))
            except KeyError:
                pass
        removal = find_removal(self._store, run_id)
        if removal is not None and name in _OUTPUT_TYPES and name in removal.outputs:
            raise _output_removed(removal, name)
        raise _unknown_run(removal)

    def log(self, run_id: str, start: int) -> bytes:
        """The run's log from the sequence number ``start`` on, as far as it goes by now."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return self._output_of_an_earlier_service(run_id, "log")
            log = run.log
        return b"" if log is None else _unless_removed(run, "log", lambda: log.read(start))

    def _get(self, run_id: str) -> _Run:
        run = self._runs.get(run_id)
        if run is None:
            raise _unknown_run(find_removal(self._store, run_id))
        return run

    def stop(self, run_id: str) -> dict[str, object]:
        """End one running run, whichever sandbox it has, and leave every other alone. It
        shows its final status once its sandbox is gone."""
        with self._lock:
            run = self._get(run_id)
            if run.status != RUNNING:
                raise RefusedError(ErrorCode.RUN_ENDED, f"the run has already ended: {run.status}")
            run.request.stopped.set()
            waiting = run.turn is not None and run.turn.cancel()
        if waiting:
            # No worker takes it any more, so it ends here.
            self._end(run, RunStatus.INTERNAL_ERROR, None)
        with self._lock:
            return {"run_id": run_id, "status": run.status}

    def kill(self) -> dict[str, object]:
        """End every running run, destroy every sandbox the backend has, and start no
        new run until :meth:`release`."""
        with self._lock:
            self._killed = True
            killed = [run for run in self._runs.values() if run.status == RUNNING]
            for run in killed:
                run.killed = True
        try:
            sandboxes = self._backend.live()
        finally:
            # Not before: a run that is told to end may destroy its sandbox itself.
            for run in killed:
                run.request.stopped.set()
        try:
            # And those that came up meanwhile. From here on a new one is destroyed by its run
            # before its task begins (open_sandbox).
            sandboxes |= self._backend.live()
        finally:
            for sandbox in sandboxes:
                self._backend.destroy(sandbox)
        return {
            "killed_runs": [run.request.run_id for run in killed],
            "destroyed_sandboxes": len(sandboxes),
        }

    def release(self) -> dict[str, object]:
        """Let runs start again after :meth:`kill`."""
        with self._lock:
            self._killed = False
        return {"released": True}

    def clear_leftovers(self) -> None:
        """Destroy every sandbox and remove every repository of a service before this one
        that did not end its runs. Only before the first run of this one."""
        for sandbox in self._leftovers():
            _LOG.warning("destroying sandbox %s: its service is gone", sandbox)
            try:
                self._backend.destroy(sandbox)
            except Exception as error:
                # A run pod that stays ends at its Job's deadline.
                _LOG.warning("cannot destroy sandbox %s: %s", sandbox, error)
        self._repositories.clear()

    def _leftovers(self) -> frozenset[SandboxId]:
        """The sandboxes there are, asked for again if the backend does not answer at once: a
        new pod's connections can be refused at first, and lite mode's Worker may start
        later than this service."""
        until = time.monotonic() + _LEFTOVERS_S
        while True:
            try:
                return self._backend.live()
            except Exception as error:
                if time.monotonic() >= until:
                    _LOG.warning("cannot ask for the sandboxes an earlier service left: %s", error)
                    return frozenset()
            time.sleep(0.5)

    def shutdown(self) -> None:
        try:
            self.kill()
        finally:
            self._executor.shutdown(wait=True, cancel_futures=True)
            # Also of the runs that never got a worker, and of those nobody asked for.
            self._repositories.clear()

    def _execute(self, run: _Run) -> None:
        # Whatever goes wrong: a run without a final status is waited for, for ever.
        status, error = RunStatus.INTERNAL_ERROR, "unexpected error"
        run.upstream = read_upstream(self._upstream_dir)
        try:
            status, error = self._run_logged(run)
        finally:
            self._end(run, status, error)

    def _end(self, run: _Run, status: RunStatus, error: str | None) -> None:
        try:
            # Before the final status shows: a run that has ended has left nothing.
            if run.repository_id is not None:
                self._repositories.remove(run.repository_id)
        except Exception:
            status, error = RunStatus.INTERNAL_ERROR, "unexpected error"
            raise
        finally:
            self._finish(run, status, error)

    def _run_logged(self, run: _Run) -> tuple[RunStatus, str | None]:
        """:meth:`_run`, with the run's log, which is complete when this returns."""
        try:
            log = RunLog(self._store, run.request.run_id)
            with self._lock:
                run.log = log
            with collecting(
                self._model_traffic, log, run.request.run_id, self._backend.why_no_process_recorder
            ):
                ended = self._run_with_packages(run)
        except Exception as error:
            run.log_lost = True
            return RunStatus.INTERNAL_ERROR, f"cannot store the run log: {error}"
        with self._lock:
            run.outputs = {**run.outputs, "log": log.key}
        return ended

    def _run_with_packages(self, run: _Run) -> tuple[RunStatus, str | None]:
        """:meth:`_run`, for the agent's box and the check box with the same fetched packages.
        A stop ends the fetch too."""
        if run.is_to_end:
            return self._run(run)
        try:
            with with_packages(self._backend, run.request) as request:
                run.submission = dataclasses.replace(run.submission, request=request)
                return self._run(run)
        except SandboxGoneError as error:
            return RunStatus.INTERNAL_ERROR, None if run.is_to_end else str(error)
        except RunRefusedError as refused:
            return refused.status, str(refused)
        except BackendError as error:
            return RunStatus.INTERNAL_ERROR, str(error)
        except OSError as error:
            return RunStatus.INTERNAL_ERROR, f"cannot fetch the packages: {error}"
        except Exception as error:
            return RunStatus.INTERNAL_ERROR, f"unexpected error: {error!r}"

    def _run(self, run: _Run) -> tuple[RunStatus, str | None]:
        """Run ``run`` in its sandbox and store its outputs; how it ended. A run that only
        ended because it was stopped has no error."""
        outputs: RunOutputs | None = None
        try:
            if not run.is_to_end:
                outputs = execute_run(self._backend, run.request)
        except SandboxGoneError as error:
            return RunStatus.INTERNAL_ERROR, None if run.is_to_end else str(error)
        except RunRefusedError as refused:
            return refused.status, str(refused)
        except BackendError as error:
            return RunStatus.INTERNAL_ERROR, str(error)
        except Exception as error:
            return RunStatus.INTERNAL_ERROR, f"unexpected error: {error!r}"
        if outputs is None:
            return RunStatus.INTERNAL_ERROR, None
        run.events = outputs.events
        try:
            self._store_outputs(run, outputs)
            # An agent that failed has no patch, and one without a change nothing to check.
            if outputs.patch and outputs.checks and not run.is_to_end:
                self._store_checks(
                    run, run_checks(self._backend, run.request, outputs.patch, outputs.checks)
                )
        except (OSError, ValueError) as error:
            return RunStatus.INTERNAL_ERROR, f"cannot store outputs: {error}"
        return outputs.summary.status, None if run.is_to_end else outputs.summary.error

    def _store_outputs(self, run: _Run, outputs: RunOutputs) -> None:
        prefix = f"runs/{run.request.run_id}"
        run.pii = outputs.pii
        # First: until the run has ended, the exporter must not take the agent's status for it.
        self._store_metadata(run, RUNNING)
        keys: dict[str, str | None] = {"patch": None}
        if outputs.patch:
            keys["patch"] = f"{prefix}/{PATCH_FILE}"
            self._store.put(f"{prefix}/{PATCH_FILE}", outputs.patch)
        self._store.put(f"{prefix}/events.jsonl", outputs.events)
        keys["events"] = f"{prefix}/events.jsonl"
        summary = json.dumps(outputs.summary.to_json()).encode()
        self._store.put(f"{prefix}/summary.json", summary)
        keys["summary"] = f"{prefix}/summary.json"
        with self._lock:
            run.outputs = {**run.outputs, **keys}

    def _store_metadata(self, run: _Run, status: str) -> None:
        metadata: dict[str, object] = {
            "amp_run_metadata": RUN_METADATA_VERSION,
            "run_id": run.request.run_id,
            "scenario": run.submission.scenario,
            "agent": run.request.agent.name,
            "status": status,
        }
        if run.pii is not None:
            # Counts only (the exporter's PII detection rate): no value, no entity type.
            metadata["pii"] = {
                "model_requests": run.pii.model_requests,
                "detections": run.pii.detections,
            }
        key = f"runs/{run.request.run_id}/run.json"
        self._store.put(key, json.dumps(metadata).encode())
        with self._lock:
            run.outputs = {**run.outputs, "metadata": key}

    def _store_checks(self, run: _Run, results: tuple[CheckResult, ...]) -> None:
        key = f"runs/{run.request.run_id}/{CHECKS_FILE}"
        facts = [_facts(result) for result in results]
        entries = [
            {
                "schema_version": _CHECKS_SCHEMA_VERSION,
                "run_id": run.request.run_id,
                **fact,
                "output": result.output,
                "omitted_bytes": result.omitted_bytes,
            }
            for fact, result in zip(facts, results, strict=True)
        ]
        self._store.put(key, b"".join(json.dumps(entry).encode() + b"\n" for entry in entries))
        with self._lock:
            run.checks = facts
            run.outputs = {**run.outputs, "checks": key}

    def _record(self, run: _Run, status: RunStatus, upstream: Value | None) -> None:
        """Store what the run ran with, before its final status shows."""
        if run.factory_state is None:
            return
        models = (
            ModelsAnswered(unknown=NOT_STORED)
            if run.log is None or run.log_lost
            else run.log.models_answered()
        )
        try:
            if upstream is None:
                run.factory_state.complete_without_a_box()
                return
            run.factory_state.complete(run.events, status, models, upstream)
        except Exception as error:
            # What was stored when the run was accepted stays, with unknown values.
            _LOG.warning("run %s: cannot store its factory state: %r", run.request.run_id, error)

    def _finish(self, run: _Run, status: RunStatus, error: str | None) -> None:
        """Store how ``run`` ended, and only then show it."""
        # The model upstream over the whole run; None: no worker took it.
        upstream = (
            None
            if run.upstream is None
            else model_upstream(run.upstream, read_upstream(self._upstream_dir))
        )
        self._record(run, status, upstream)
        usage = _usage(run, upstream)
        while True:
            ended = _ended(run, status, error)
            if run.outputs["metadata"] is not None or ended[0] in (STOPPED, KILLED):
                try:
                    self._store_metadata(run, ended[0])
                except Exception as failure:
                    # The run has ended all the same; only the exporter does not learn it.
                    _LOG.warning("run %s: cannot store its status: %s", run.request.run_id, failure)
            with self._lock:
                # A stop or a kill that came meanwhile was accepted, so it counts.
                if _ended(run, status, error) == ended:
                    run.status, run.exit_code, run.error = ended
                    run.usage = usage
                    return


def _usage(run: _Run, upstream: Value | None) -> dict[str, object]:
    """What ``run``, which has ended, used. One that no worker took used nothing."""
    name = None if upstream is None else cast(str | None, upstream["value"])
    if run.log is not None:
        return run.log.usage(name, lost=run.log_lost)
    nothing = Usage()
    if run.log_lost:
        nothing.lacks(NOT_STORED)
    return nothing.report(name)


def _ended(run: _Run, status: RunStatus, error: str | None) -> tuple[str, int, str | None]:
    """The final status, exit code and error of ``run``, whose last step ended with ``status``
    and ``error``."""
    if run.killed:
        return KILLED, int(RunStatus.INTERNAL_ERROR), "stopped by amp kill"
    if run.is_to_end:
        but = f", but: {error}" if error else ""
        return STOPPED, int(RunStatus.INTERNAL_ERROR), f"stopped by request{but}"
    return status.label, int(status), error


def create_app(
    *,
    agents_file: Path,
    backend: SandboxBackend,
    store: ObjectStore,
    workers: int = 2,
    run_id: Callable[[], str] = new_run_id,
    upstream_dir: Path | None = None,
    handover: Path | None = None,
    repository_ttl_s: float = REPOSITORY_TTL_S,
    run_log: ModelTraffic | None = None,
    amp_commit: str = "",
    keep_outputs: timedelta | None = None,
    cleanup_interval_s: float = CLEANUP_INTERVAL_S,
) -> Starlette:
    """The sandbox service. Agent definitions come only from ``agents_file``. The key
    proxy's active upstream is read from ``upstream_dir`` on every request for it and at each
    run's start and end. ``handover`` is
    the hand-over storage, a directory whose whole content is this service's and, but for
    the package cache, is removed at its start and end; without one, a temporary directory.
    ``run_log`` is where the run logs' entries about the model traffic come from; without one,
    each log says that they are missing. ``amp_commit`` is the commit of AMP that ``./setup``
    installed this service from.
    A run's large outputs are deleted once it is older than ``keep_outputs``; None: never."""
    agents = load_agent_definitions(agents_file)
    temporary = tempfile.TemporaryDirectory(prefix="amp-handover-") if handover is None else None
    repositories = Repositories(
        handover or Path(cast(tempfile.TemporaryDirectory[str], temporary).name),
        backend.max_bundle_bytes,
        repository_ttl_s,
    )
    runs = _Runs(backend, store, repositories, workers, run_log, amp_commit, upstream_dir)

    async def announce_repository(request: Request) -> JSONResponse:
        repository_id = repositories.announce(parse_announcement(await _json_body(request)))
        asyncio.get_running_loop().call_later(repository_ttl_s, repositories.expire, repository_id)
        return JSONResponse({"repository_id": repository_id}, status_code=201)

    async def put_repository(request: Request) -> JSONResponse:
        repository_id = str(request.path_params["repository_id"])
        commit = await repositories.receive(repository_id, request.stream())
        return JSONResponse({"repository_id": repository_id, "base_commit": commit})

    async def post_run(request: Request) -> JSONResponse:
        body = await _json_body(request)
        run = runs.submit(parse_run_request(body, agents, repositories, run_id()))
        return JSONResponse({"run_id": run.request.run_id, "status": RUNNING}, status_code=202)

    async def list_runs(_: Request) -> JSONResponse:
        return JSONResponse(runs.views())

    async def start_or_list_runs(request: Request) -> JSONResponse:
        return await (post_run if request.method == "POST" else list_runs)(request)

    async def get_run(request: Request) -> JSONResponse:
        return JSONResponse(runs.view(str(request.path_params["run_id"])))

    async def stop_run(request: Request) -> JSONResponse:
        stopping = await run_in_threadpool(runs.stop, str(request.path_params["run_id"]))
        return JSONResponse(stopping, status_code=202)

    async def get_output(request: Request) -> Response:
        name = str(request.path_params["name"])
        data = runs.output(str(request.path_params["run_id"]), name)
        if isinstance(data, bytes):
            return Response(data, media_type=_OUTPUT_TYPES[name])
        return StreamingResponse(data, media_type=_OUTPUT_TYPES[name])

    async def get_log(request: Request) -> Response:
        try:
            start = start_of(request.query_params.get("from"))
        except ValueError as error:
            raise _invalid(str(error)) from error
        entries = await run_in_threadpool(runs.log, str(request.path_params["run_id"]), start)
        return Response(entries, media_type=_OUTPUT_TYPES["log"])

    async def get_upstream(_: Request) -> JSONResponse:
        upstream = read_upstream(upstream_dir)
        return JSONResponse({"name": upstream.name, "leaving": upstream.leaving})

    async def kill(_: Request) -> JSONResponse:
        return JSONResponse(await run_in_threadpool(runs.kill))

    async def release(_: Request) -> JSONResponse:
        return JSONResponse(runs.release())

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None]:
        await run_in_threadpool(runs.clear_leftovers)
        cleanup = (
            None
            if keep_outputs is None
            else Cleanup(store, keep_outputs, runs.remove_large_outputs, cleanup_interval_s)
        )
        if cleanup is not None:
            cleanup.start()
        try:
            yield
        finally:
            if cleanup is not None:
                await run_in_threadpool(cleanup.end)
            await run_in_threadpool(runs.shutdown)
            if temporary is not None:
                temporary.cleanup()

    operations = Router(
        [
            # One route, so that the header Allow of a refusal names both methods.
            Route("/runs", start_or_list_runs, methods=["POST", "GET"]),
            Route("/runs/{run_id}", get_run, methods=["GET"]),
            Route("/runs/{run_id}/stop", stop_run, methods=["POST"]),
            Route("/runs/{run_id}/outputs/{name}", get_output, methods=["GET"]),
            Route("/runs/{run_id}/log", get_log, methods=["GET"]),
            Route("/repositories", announce_repository, methods=["POST"]),
            Route("/repositories/{repository_id}", put_repository, methods=["PUT"]),
            Route("/upstream", get_upstream, methods=["GET"]),
            Route("/kill", kill, methods=["POST"]),
            Route("/kill/release", release, methods=["POST"]),
        ],
        redirect_slashes=False,
    )
    app = Starlette(
        routes=[Mount(f"/{VERSION}", app=operations)],
        middleware=[Middleware(ProgramsOnly, hosts=HOSTS, refuse=refuse)],
        exception_handlers=EXCEPTION_HANDLERS,
        lifespan=lifespan,
    )
    app.router.redirect_slashes = False
    return app


async def _json_body(request: Request) -> object:
    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        raise RefusedError(ErrorCode.BODY_TOO_LARGE, "the body is too large")
    try:
        return cast(object, json.loads(raw))
    except (ValueError, RecursionError) as error:
        # ValueError: not JSON, not UTF-8, or a number with too many digits.
        raise RefusedError(ErrorCode.INVALID_JSON, "the body must be JSON") from error
