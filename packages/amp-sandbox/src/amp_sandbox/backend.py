"""The SandboxBackend interface: what the sandbox service needs from any sandbox.

A backend runs one run in one sandbox through four steps: ``start`` creates the
sandbox with the workspace at the base commit, ``exec`` runs the task as the agent,
``collect`` returns the run's outputs (patch, event file, run summary) and
``destroy`` removes the sandbox. ``stop`` ends the task early. The microVM backend
(agent-microbox in a Kubernetes Job) and the container backend (a Cloudflare Sandbox SDK
Worker) both implement it; the fake backend stands in for them in T1.

The outputs have the shape agent-microbox gives them: the event file is JSONL in
microbox's event schema, the run summary carries microbox's status names and exit
codes, and the patch is ``git diff --binary`` against the base commit.

A run whose repository names checks gets a second sandbox once its agent has finished, the
check box: a request with the agent's ``patch`` (:mod:`amp_sandbox.checks`).
"""

import re
import threading
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import NewType, Protocol

from amp_common.ids import DUMMY_CREDENTIAL

#: Identifies one sandbox of a backend (a Job name, a Worker sandbox id, ...).
SandboxId = NewType("SandboxId", str)

#: Identifies the fetched packages of one run at the backend that fetched them.
PackagesId = NewType("PackagesId", str)

#: The model key every agent sees. The real credential never enters a sandbox.
DUMMY_MODEL_KEY = DUMMY_CREDENTIAL

#: The event schema version agent-microbox writes and AMP reads.
EVENT_SCHEMA_VERSION = 1

_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


class RunStatus(IntEnum):
    """A run's outcome: agent-microbox's v1 run status names and exit codes (its
    configuration.md). The member's lower-case name is the status agent-microbox writes."""

    SUCCEEDED = 0
    INTERNAL_ERROR = 1
    POLICY_REJECTED = 4
    LIMIT_REACHED = 5
    PATCH_REJECTED = 6
    AGENT_FAILED = 7
    HOOK_BLOCKED = 8
    IMAGE_REJECTED = 9
    LOGIN_STATE_FOUND = 10
    TOOLCHAIN_REJECTED = 11
    PACKAGES_REJECTED = 12

    @property
    def label(self) -> str:
        """The status name as agent-microbox writes it, e.g. ``agent_failed``."""
        return self.name.lower()


@dataclass(frozen=True)
class AgentDefinition:
    """A reviewed agent definition, read from deployed configuration only."""

    name: str
    image: str
    profiles: tuple[str, ...]
    secret_source: str
    #: The one model the agent works with; None for an agent that names its own, or none.
    model: str | None = None


@dataclass(frozen=True)
class Check:
    """A command that the platform runs on an agent's patch, named by the repository config
    of the start commit."""

    name: str
    command: str


class CheckStatus(StrEnum):
    """How a check ended. Only ``passed`` speaks for the patch."""

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    ERROR = "error"
    """The platform could not run it, or did not get its result."""


@dataclass(frozen=True)
class CheckResult:
    check: Check
    status: CheckStatus
    #: The command's exit code, None when it did not exit on its own.
    exit_code: int | None = None
    duration_ms: int = 0
    #: What the command printed, its end when that is too much. Untrusted text.
    output: str = ""
    #: How many bytes of the output are missing before it.
    omitted_bytes: int = 0
    #: Why there is no result of the command itself.
    error: str | None = None


@dataclass(frozen=True)
class RunRequest:
    """One run: which agent solves which task on which workspace at which commit.

    The workspace is a repository the backend can clone, or one that the caller handed over:
    a git bundle of the base commit (:mod:`amp_sandbox.workspace`), untrusted.

    With a ``patch``, the sandbox is the run's check box instead: it holds the base commit with
    that patch, it runs the base commit's checks and not the task, and it reaches neither the
    model nor any host, whatever the agent's profiles allow.

    ``packages`` are those that the base commit's lockfiles name, from the backend's own
    ``fetch_packages``. :func:`amp_sandbox.run.with_packages` puts them here, once for a run, so
    that its check box gets the ones its agent had.

    ``time_limit_s`` bounds the sandbox instead of the backend's ``wall_clock_limit_s``; a run's
    check box has the same limit once more.

    ``stopped`` is set when the run is to end, at whichever step it is: a backend ends what it
    does before there is a sandbox, and :func:`amp_sandbox.run.open_sandbox` ends that one.
    """

    run_id: str
    agent: AgentDefinition
    workspace_repository: str | None
    base_commit: str
    task: str
    workspace_bundle: Path | None = None
    patch: bytes | None = None
    packages: PackagesId | None = None
    time_limit_s: float | None = None
    stopped: threading.Event = field(default_factory=threading.Event, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not _COMMIT.fullmatch(self.base_commit):
            raise ValueError("base_commit must be a full lower-case hex commit id")
        if (self.workspace_repository is None) == (self.workspace_bundle is None):
            raise ValueError("a run has either a workspace_repository or a workspace_bundle")
        if self.workspace_repository is not None and self.workspace_repository.startswith("-"):
            raise ValueError("workspace_repository must not start with '-'")


@dataclass(frozen=True)
class ExecResult:
    """How the agent's task ended inside the sandbox."""

    exit_code: int | None
    """The agent's exit code, ``None`` when it did not exit on its own."""
    limit_reached: bool


@dataclass(frozen=True)
class DenialCounts:
    """Denial counts as in agent-microbox's ``run_finished`` event."""

    dns: int
    tcp: int
    secret_violation: int


@dataclass(frozen=True)
class RunSummary:
    """The run summary: the facts of agent-microbox's ``run_finished`` event."""

    run_id: str
    status: RunStatus
    error: str | None
    duration_ms: int
    denials: DenialCounts

    @property
    def exit_code(self) -> int:
        return int(self.status)

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "run_id": self.run_id,
            "status": self.status.label,
            "exit_code": self.exit_code,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "denials": {
                "dns": self.denials.dns,
                "tcp": self.denials.tcp,
                "secret_violation": self.denials.secret_violation,
            },
        }


@dataclass(frozen=True)
class PiiCounts:
    """A run's model requests the PII service scanned, and the PII values it detected.

    Counts only, never which values or of which type: they are AMP's run metadata, from
    which the exporter takes the run's PII detection rate (a drift signal, ADR-0007).
    """

    model_requests: int
    detections: int


@dataclass(frozen=True)
class RunOutputs:
    """What ``collect`` returns. ``patch`` is empty when the run kept no patch.

    ``pii`` is set by a backend whose model path goes through the PII service and only for
    a run with at least one model request the PII service scanned; otherwise None.

    ``checks`` are those that the base commit's repository config names, for the caller to have
    run on the patch. ``check_results`` are a check box's, as far as it got.
    """

    patch: bytes
    events: bytes
    summary: RunSummary
    pii: PiiCounts | None = None
    checks: tuple[Check, ...] = ()
    check_results: tuple[CheckResult, ...] = ()


class BackendError(Exception):
    """A backend step failed. The run ends as ``internal_error``, unless it is a
    :class:`RunRefusedError`."""


class RunRefusedError(BackendError):
    """The run was refused before its agent started, for what it asks for: it ends with
    ``status`` instead of ``internal_error``."""

    def __init__(self, status: RunStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


class SandboxGoneError(BackendError):
    """The sandbox was destroyed (for example by ``amp kill``) while it was in use."""


#: How the summary and the event file of a sandbox say that ``stop`` ended its task.
STOPPED_MESSAGE = "stopped before the task had ended"


class SandboxBackend(Protocol):
    """A place to run runs. Every method may raise :class:`BackendError`."""

    @property
    def max_bundle_bytes(self) -> int:
        """The largest git bundle of a base commit this backend starts a run on."""
        ...

    @property
    def why_no_process_recorder(self) -> str | None:
        """Why this backend's sandboxes never report which programs ran in them, as the run
        log says it; None when they do."""
        ...

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        """Download the packages that the lockfiles of the base commit's repository config name,
        before the run has a sandbox; None when it names none (:mod:`amp_sandbox.package_fetch`).

        No code of a package runs, and only files with the hash of their lockfile are kept.
        Raises :class:`RunRefusedError` with ``PACKAGES_REJECTED`` for a package that cannot be
        had like that, and :class:`SandboxGoneError` once the request is ``stopped``; either way
        it leaves nothing behind. Its time is bounded, and no part of the request's
        ``time_limit_s``, which is the sandboxes'. A backend that cannot do this answers
        None, and its ``start`` refuses a repository config with lockfiles.
        """
        ...

    def remove_packages(self, packages: PackagesId) -> None:
        """Delete fetched packages. Idempotent."""
        ...

    @property
    def wall_clock_limit_s(self) -> float:
        """How long a sandbox may take when its request has no ``time_limit_s``."""
        ...

    def start(self, request: RunRequest) -> SandboxId:
        """Create a sandbox holding the workspace at the base commit.

        The base commit's repository config (:mod:`amp_sandbox.repository_config`) decides the
        toolchains and limits. A config that is refused ends the run before its agent starts:
        with :class:`RunRefusedError` here, or in the run's summary.

        A start that fails leaves no sandbox behind. What the backend itself does with the
        workspace is bounded in time, and ends with :class:`SandboxGoneError` once the
        request is ``stopped``. The request's ``workspace_bundle`` stays the caller's, which
        has the run's check box started from it too.
        """
        ...

    def exec(self, sandbox: SandboxId) -> ExecResult:
        """Run the task as the agent until it exits or a limit is reached."""
        ...

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        """Return the run's patch, event file and run summary."""
        ...

    def stop(self, sandbox: SandboxId) -> None:
        """End the task, and leave the sandbox. ``exec`` then returns, and ``collect`` has the
        events so far, a summary with ``internal_error``, as agent-microbox ends a run whose
        box is stopped, and no patch. Raises BackendError when it cannot: there is no such
        sandbox, or its task has not begun. Safe during ``exec``, and without effect after it.
        """
        ...

    def destroy(self, sandbox: SandboxId) -> None:
        """Remove the sandbox and everything in it. Idempotent; safe during ``exec``."""
        ...

    def live(self) -> frozenset[SandboxId]:
        """The sandboxes of this backend that exist right now."""
        ...
