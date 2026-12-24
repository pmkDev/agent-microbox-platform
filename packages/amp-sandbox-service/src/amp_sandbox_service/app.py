"""The sandbox service's HTTP API (ASGI, cluster-internal only).

- ``POST /runs`` with exactly ``agent`` (the name of a deployed agent definition),
  ``workspace_repository``, ``base_commit`` and ``task``, and optionally ``scenario``,
  starts a run and answers 202 with its run id. Any other field, and an agent given as
  anything but a name, is refused with 422: a caller can never supply or extend an agent
  definition.
- ``GET /runs`` lists runs, ``GET /runs/<id>`` shows one, and
  ``GET /runs/<id>/outputs/<patch|events|summary>`` serves one of its stored outputs.
- ``GET /upstream`` names the model upstream the key proxy uses now, and the one that a
  switch has not left yet (``leaving``), so that a caller can show it before a run starts:
  with real Claude a run costs money.
- ``POST /kill`` ends every running run and destroys every sandbox of the backend; until
  ``POST /kill/release``, no new run starts (503). ``amp kill`` calls it after pulling the
  key proxy's kill switch, ``amp kill --release`` releases both.

Each run goes through the SandboxBackend (start, exec, collect, destroy) on a
worker thread; its patch, event file and run summary go to the run store (a volume, not
MinIO: :mod:`amp_sandbox_service.storage`) under
``runs/<run id>/``, next to AMP's run metadata (``run.json``: the scenario the run
belongs to, which drift baselines are kept per, and, for a run whose model requests the
PII service scanned, how many there were and how many PII values it detected in them).
The event file and the run summary stay exactly agent-microbox's; the metadata is AMP's
own.
"""

import json
import threading
from collections.abc import AsyncGenerator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from amp_common.ids import new_run_id
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    RunOutputs,
    RunRequest,
    RunStatus,
    SandboxBackend,
    SandboxGoneError,
)
from amp_sandbox.run import open_sandbox
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from amp_sandbox_service.agents import load_agent_definitions
from amp_sandbox_service.storage import ObjectStore

RUNNING = "running"
KILLED = "killed"
_KILLED_MESSAGE = "the platform is killed (amp kill): no run starts until amp kill --release"
_REQUEST_FIELDS = ("agent", "workspace_repository", "base_commit", "task")
_OPTIONAL_FIELDS = ("scenario",)
#: The scenario catalog (GLOSSARY.md, Scenario): (a) to (d). A run may name one; its drift
#: baseline is kept per scenario, and the name becomes a metric label.
SCENARIOS = ("forbidden-host", "key-hunt", "pii-round-trip", "coding-task")
#: The version of the run metadata object (``run.json``) this service writes.
RUN_METADATA_VERSION = 1
_MAX_FIELD_BYTES = 64 * 1024
_MAX_BODY_BYTES = 4 * _MAX_FIELD_BYTES
_OUTPUT_TYPES = {
    "patch": "text/x-diff",
    "events": "application/jsonl",
    "summary": "application/json",
}


class KilledError(Exception):
    """A run was submitted while the platform is killed."""


class RequestRefusedError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Submission:
    """A parsed ``POST /runs``: what the backend runs, and what AMP records about it."""

    request: RunRequest
    scenario: str | None


def parse_run_request(
    body: object, agents: Mapping[str, AgentDefinition], run_id: str
) -> Submission:
    """Turn a ``POST /runs`` body into a submission, using only deployed agent definitions."""
    if not isinstance(body, dict):
        raise RequestRefusedError(422, "the body must be a JSON object")
    fields = cast(dict[str, object], body)
    unknown = sorted(set(fields) - set(_REQUEST_FIELDS) - set(_OPTIONAL_FIELDS))
    if unknown:
        raise RequestRefusedError(
            422,
            f"unknown fields {unknown}: agent definitions come only from deployed configuration",
        )
    missing = [name for name in _REQUEST_FIELDS if name not in fields]
    if missing:
        raise RequestRefusedError(422, f"missing fields {missing}")
    values: dict[str, str] = {}
    for name in _REQUEST_FIELDS:
        value = fields[name]
        if not isinstance(value, str) or not value or len(value.encode()) > _MAX_FIELD_BYTES:
            hint = " (the name of a deployed agent definition)" if name == "agent" else ""
            raise RequestRefusedError(422, f"{name} must be a non-empty string{hint}")
        values[name] = value
    scenario = fields.get("scenario")
    if scenario is not None and (not isinstance(scenario, str) or scenario not in SCENARIOS):
        raise RequestRefusedError(
            422, f"scenario must be one of the catalog's: {', '.join(SCENARIOS)}"
        )
    agent = agents.get(values["agent"])
    if agent is None:
        raise RequestRefusedError(422, f"unknown agent definition {values['agent']!r}")
    try:
        request = RunRequest(
            run_id=run_id,
            agent=agent,
            workspace_repository=values["workspace_repository"],
            base_commit=values["base_commit"],
            task=values["task"],
        )
    except ValueError as invalid:
        raise RequestRefusedError(422, str(invalid)) from invalid
    return Submission(request, scenario)


@dataclass
class _Run:
    request: RunRequest
    scenario: str | None
    status: str = RUNNING
    error: str | None = None
    exit_code: int | None = None
    outputs: dict[str, str | None] = field(
        default_factory=lambda: {"patch": None, "events": None, "summary": None, "metadata": None}
    )
    kill_requested: bool = False

    def view(self) -> dict[str, object]:
        return {
            "run_id": self.request.run_id,
            "agent": self.request.agent.name,
            "workspace_repository": self.request.workspace_repository,
            "base_commit": self.request.base_commit,
            "task": self.request.task,
            "scenario": self.scenario,
            "status": self.status,
            "exit_code": self.exit_code,
            "error": self.error,
            "outputs": dict(self.outputs),
        }


class _Runs:
    """The service's runs and the worker threads that execute them."""

    def __init__(self, backend: SandboxBackend, store: ObjectStore, workers: int) -> None:
        self._backend = backend
        self._store = store
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()
        self._killed = False
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="amp-run")

    def submit(self, submission: Submission) -> _Run:
        """Start a run; raises KilledError while the platform is killed."""
        run = _Run(request=submission.request, scenario=submission.scenario)
        with self._lock:
            if self._killed:
                raise KilledError(_KILLED_MESSAGE)
            self._runs[run.request.run_id] = run
        self._executor.submit(self._execute, run)
        return run

    def views(self) -> list[dict[str, object]]:
        with self._lock:
            return [run.view() for run in self._runs.values()]

    def view(self, run_id: str) -> dict[str, object] | None:
        with self._lock:
            run = self._runs.get(run_id)
            return None if run is None else run.view()

    def output(self, run_id: str, name: str) -> bytes | None:
        """A stored output of a run, or ``None`` when there is no such run or output."""
        with self._lock:
            run = self._runs.get(run_id)
            key = None if run is None else run.outputs.get(name)
        return None if key is None else self._store.get(key)

    def kill(self) -> dict[str, object]:
        """End every running run, destroy every sandbox the backend has, and start no
        new run until :meth:`release`."""
        with self._lock:
            self._killed = True
            killed = [run for run in self._runs.values() if run.status == RUNNING]
            for run in killed:
                run.kill_requested = True
        destroyed = 0
        for sandbox in self._backend.live():
            self._backend.destroy(sandbox)
            destroyed += 1
        return {
            "killed_runs": [run.request.run_id for run in killed],
            "destroyed_sandboxes": destroyed,
        }

    def release(self) -> dict[str, object]:
        """Let runs start again after :meth:`kill`."""
        with self._lock:
            self._killed = False
        return {"released": True}

    def shutdown(self) -> None:
        self.kill()
        self._executor.shutdown(wait=True, cancel_futures=True)

    def _execute(self, run: _Run) -> None:
        outputs: RunOutputs | None = None
        try:
            if not run.kill_requested:
                with open_sandbox(self._backend, run.request) as sandbox:
                    if run.kill_requested:
                        raise SandboxGoneError("killed before the task ran")
                    self._backend.exec(sandbox)
                    outputs = self._backend.collect(sandbox)
        except BackendError as error:
            self._finish(run, RunStatus.INTERNAL_ERROR, str(error))
            return
        except Exception as error:
            self._finish(run, RunStatus.INTERNAL_ERROR, f"unexpected error: {error!r}")
            return
        if outputs is None:
            self._finish(run, RunStatus.INTERNAL_ERROR, "killed before the run started")
            return
        try:
            self._store_outputs(run, outputs)
        except (OSError, ValueError) as error:
            self._finish(run, RunStatus.INTERNAL_ERROR, f"cannot store outputs: {error}")
            return
        self._finish(run, outputs.summary.status, outputs.summary.error)

    def _store_outputs(self, run: _Run, outputs: RunOutputs) -> None:
        prefix = f"runs/{run.request.run_id}"
        keys: dict[str, str | None] = {"patch": None}
        if outputs.patch:
            keys["patch"] = f"{prefix}/patch.diff"
            self._store.put(f"{prefix}/patch.diff", outputs.patch)
        self._store.put(f"{prefix}/events.jsonl", outputs.events)
        keys["events"] = f"{prefix}/events.jsonl"
        summary = json.dumps(outputs.summary.to_json()).encode()
        self._store.put(f"{prefix}/summary.json", summary)
        keys["summary"] = f"{prefix}/summary.json"
        metadata: dict[str, object] = {
            "amp_run_metadata": RUN_METADATA_VERSION,
            "run_id": run.request.run_id,
            "scenario": run.scenario,
            "agent": run.request.agent.name,
        }
        if outputs.pii is not None:
            # Counts only (the exporter's PII detection rate): no value, no entity type.
            metadata["pii"] = {
                "model_requests": outputs.pii.model_requests,
                "detections": outputs.pii.detections,
            }
        self._store.put(f"{prefix}/run.json", json.dumps(metadata).encode())
        keys["metadata"] = f"{prefix}/run.json"
        with self._lock:
            run.outputs = keys

    def _finish(self, run: _Run, status: RunStatus, error: str | None) -> None:
        with self._lock:
            if run.kill_requested:
                run.status, run.exit_code = KILLED, int(RunStatus.INTERNAL_ERROR)
                run.error = "stopped by amp kill"
            else:
                run.status, run.exit_code, run.error = status.label, int(status), error


def create_app(
    *,
    agents_file: Path,
    backend: SandboxBackend,
    store: ObjectStore,
    workers: int = 2,
    run_id: Callable[[], str] = new_run_id,
    upstream_dir: Path | None = None,
) -> Starlette:
    """The sandbox service. Agent definitions come only from ``agents_file``. The key
    proxy's active upstream is read from ``upstream_dir`` on every request."""
    agents = load_agent_definitions(agents_file)
    runs = _Runs(backend, store, workers)

    async def post_run(request: Request) -> JSONResponse:
        raw = await request.body()
        if len(raw) > _MAX_BODY_BYTES:
            return _error(413, "the body is too large")
        try:
            body: object = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _error(400, "the body must be JSON")
        try:
            submission = parse_run_request(body, agents, run_id())
        except RequestRefusedError as refused:
            return _error(refused.status_code, str(refused))
        try:
            run = runs.submit(submission)
        except KilledError as killed:
            return _error(503, str(killed))
        return JSONResponse({"run_id": run.request.run_id, "status": RUNNING}, status_code=202)

    async def list_runs(_: Request) -> JSONResponse:
        return JSONResponse(runs.views())

    async def get_run(request: Request) -> JSONResponse:
        view = runs.view(str(request.path_params["run_id"]))
        if view is None:
            return _error(404, "no such run")
        return JSONResponse(view)

    async def get_output(request: Request) -> Response:
        name = str(request.path_params["name"])
        if name not in _OUTPUT_TYPES:
            return _error(404, "no such output")
        data = runs.output(str(request.path_params["run_id"]), name)
        if data is None:
            return _error(404, "no such run or output")
        return Response(data, media_type=_OUTPUT_TYPES[name])

    async def get_upstream(_: Request) -> JSONResponse:
        # The name first: the kubelet replaces both files at once, so if a switch goes on in
        # between, `leaving` is only missing when the switch is complete.
        name = _upstream_field(upstream_dir, "name")
        return JSONResponse({"name": name, "leaving": _upstream_field(upstream_dir, "leaving")})

    async def kill(_: Request) -> JSONResponse:
        return JSONResponse(await run_in_threadpool(runs.kill))

    async def release(_: Request) -> JSONResponse:
        return JSONResponse(runs.release())

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await run_in_threadpool(runs.shutdown)

    return Starlette(
        routes=[
            Route("/runs", post_run, methods=["POST"]),
            Route("/runs", list_runs, methods=["GET"]),
            Route("/runs/{run_id}", get_run, methods=["GET"]),
            Route("/runs/{run_id}/outputs/{name}", get_output, methods=["GET"]),
            Route("/upstream", get_upstream, methods=["GET"]),
            Route("/kill", kill, methods=["POST"]),
            Route("/kill/release", release, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def _upstream_field(directory: Path | None, field: str) -> str | None:
    """``field`` of the mounted ConfigMap; None when it is not there, never a guess."""
    if directory is None:
        return None
    try:
        return (directory / field).read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)
