"""The microVM backend's runner: what runs in a run's Job pod, next to the forwarder.

Its commands, all in the runner image (``packages/amp-sandbox/Dockerfile.microvm-runner``):

``amp-microvm-runner gate --canary <host:port>``
    The pod's first init container. It returns only once the pod's NetworkPolicy is
    enforced: k3s's policy controller programs a new pod's rules a few seconds after the
    pod starts, and until then its traffic is not filtered. The canary is an address
    every run pod is denied (the API server); the gate waits until several connections
    in a row to it fail, and fails the pod if they never do. Nothing else of the run
    starts before it returns: not the forwarder, not microbox, not the agent.

``amp-microvm-runner run``
    The main container. It refuses to run when its own UID is the guest agent's UID
    (microbox must run under a UID other than the guest agent UID, see the spec), checks
    the untrusted workspace bundle out at the base commit
    (:func:`amp_sandbox.workspace.unpack_start_commit`), waits for the forwarder on the pod's
    loopback, and runs ``microbox run`` with the agent definition's image and profiles, both
    from the image store (``--store``),
    ``--base`` the base commit and the task. The base commit's repository config
    (:mod:`amp_sandbox.repository_config`) adds the toolchains and the box's limits; one that is
    refused ends the run as ``policy_rejected`` before microbox starts, and so does a
    ``.microbox.toml`` with hooks, hosts or anything else but limits and toolchains (ADR-0018).
    The sandbox service's wall-clock limit covers the whole run, setup included: when it is
    reached the runner kills microbox and destroys the box with ``microbox stop --all``. It
    prints one result line on stdout (:data:`RESULT_MARKER`), which the backend reads from the
    container's log. A run that is stopped, which the backend says with a file next to the
    bundle, ends the same way.

    The packages that its lockfiles name go into the box from what was fetched, each checked
    against the lockfile again (:mod:`amp_sandbox.package_folder`).

``amp-microvm-runner store``
    The main container of the pod that fills the image store, which ./setup starts
    (:func:`amp_sandbox.image_store.fill`, ADR-0022). Only that pod can write the store and reach
    a registry; run pods read the store and reach neither.

``amp-microvm-runner fetch``
    The main container of a run's package fetch, a pod of its own before the others
    (:func:`amp_sandbox.package_fetch.run_fetch`, ADR-0020). It prints a result line too.

``amp-microvm-runner check``
    The main container of a run's check box: the same, for the start commit's checks on the
    agent's patch (:mod:`amp_sandbox.check_runner`). There is no forwarder in its pod.

The event file is microbox's, with the changes that docs/microvm-backend.md (Event file) lists:
AMP's run id in ``run_id`` with microbox's in ``microbox_run_id``, and the start commit in
``run_started`` (the schema version stays).
When the runner itself ends the run (its UID guard, a failed checkout, a refused repository
config, the wall-clock limit), it writes the records microbox would have written,
``limit_reached`` and ``run_finished``, marked ``"recorded_by": "amp-microvm-runner"``.
"""

import argparse
import base64
import contextlib
import dataclasses
import json
import os
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from amp_common.ids import DUMMY_CREDENTIAL

from amp_sandbox.backend import (
    STOPPED_MESSAGE,
    BackendError,
    Check,
    CheckResult,
    RunStatus,
)
from amp_sandbox.image_store import StoreError, fill
from amp_sandbox.lockfiles import MAX_LOCKFILES_BYTES, LockfileError, locked_packages
from amp_sandbox.package_fetch import PACKAGES_DIR, PackageError, run_fetch
from amp_sandbox.package_folder import (
    MAX_PROBLEM_BYTES,
    NOT_FETCHED,
    BoxedPackages,
    prepare_folder,
    problem_message,
)
from amp_sandbox.repository_config import (
    CONFIG_NAME,
    DEFAULT_LIMITS,
    MICROBOX_POLICY,
    BoxLimit,
    RepositoryConfig,
    RepositoryConfigError,
    check_limits,
    read_lockfiles,
    read_microbox_policy,
    read_repository_config,
)
from amp_sandbox.workspace import (
    commit_with_files,
    head_commit,
    patch_applies,
    read_patched_file,
    unpack_start_commit,
)

#: The line the result is printed on: this prefix, then base64 of the result JSON.
RESULT_MARKER = "AMP-MICROVM-RESULT "
RESULT_VERSION = 1
#: Where the run's input ConfigMap is mounted: ``run.json``.
INPUT_DIR = Path("/var/run/amp/input")
#: Where the run's directory of the hand-over storage is mounted, read-only, and the bundle
#: in it.
WORKSPACE_DIR = Path("/var/run/amp/workspace")
BUNDLE_NAME = "workspace.bundle"
#: Where the image store is mounted, read-only: the signed box images and toolchain bundles
#: that :mod:`amp_sandbox.image_store` put there. microbox takes both from there and nothing
#: from the network (ADR-0022).
STORE_DIR = Path("/var/run/amp/store")
#: Next to the bundle, for a check box only: the agent's patch.
PATCH_NAME = "agent.patch"
#: Next to the bundle, from the moment the backend stops the run: an empty file.
STOP_NAME = "stop"
#: The run pod's emptyDir: the microsandbox home, the checkout, microbox's state and
#: outputs. Kubelet makes an emptyDir world-writable without the sticky bit, which msb
#: refuses above its home ("permits path substitution") unless a directory of its own
#: user with mode 0700 lies between: the image's /amp is that directory. The paths are
#: short on purpose: msb derives Unix socket paths from its home, and they must stay
#: below 108 bytes.
WORK_DIR = Path("/amp/w")
#: The microsandbox runtime in the image, linked into the microsandbox home at start.
MSB_DIR = Path("/opt/microsandbox")
#: The forwarder on the pod's loopback, as microbox's amp-forwarder profile expects it,
#: and the CA its certificate for the host-service name chains to.
FORWARDER = ("127.0.0.1", 8443)
FORWARDER_CA = Path("/var/run/amp/forwarder/ca.pem")
FORWARDER_NAME = "host.microsandbox.internal"
#: What the agent in the box sees: the dummy key, and the forwarder as its model API.
MODEL_KEY = DUMMY_CREDENTIAL
MODEL_BASE_URL = "https://host.microsandbox.internal:8443"
RECORDED_BY = "amp-microvm-runner"
EVENT_SCHEMA_VERSION = 1

_FORWARDER_WAIT_S = 60.0
_STOP_TIMEOUT_S = 90.0
#: How long a killed microbox and its box may take to be gone.
_GONE_TIMEOUT_S = 10.0
#: How much of its reason a ``microbox stop --all`` that failed gets into the run's error.
_MAX_STOP_REASON = 500
#: How long microbox lets a task run by default (its configuration.md, Default limits).
MICROBOX_WALL_CLOCK_MS = 30 * 60 * 1000
#: How often the runner looks whether the run is stopped.
_LOOK_EVERY_S = 1.0
#: How often a box is started when a signature check of it did not finish.
_BOX_STARTS = 3
#: What microbox says of the box image or a toolchain when cosign did not finish; a refused
#: signature, a wrong digest or an entry that the image store lacks is said otherwise and ends
#: the run at once. These are agent-microbox's words: check them when its version is raised.
_TIMED_OUT = "cosign did not finish within"
_REJECTED = (RunStatus.IMAGE_REJECTED.label, RunStatus.TOOLCHAIN_REJECTED.label)
_EXIT_INTERNAL_ERROR = 1
_EXIT_LIMIT_REACHED = 5

#: The names under which Claude Code asks for a model (its docs, model configuration): the
#: session's, what each alias means, and the one for its helpers, new and deprecated.
MODEL_VARIABLES = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- gate ---------------------------------------------------------------------------------


def _blocked(host: str, port: int, timeout_s: float) -> bool:
    try:
        socket.create_connection((host, port), timeout=timeout_s).close()
    except OSError:
        return True
    return False


def wait_for_policy(
    canary: str,
    *,
    timeout_s: float = 120.0,
    consecutive: int = 3,
    interval_s: float = 1.0,
    connect_timeout_s: float = 2.0,
) -> bool:
    """True once ``consecutive`` connections in a row to ``canary`` failed, False if
    that did not happen within ``timeout_s``."""
    host, port = split_address(canary)
    deadline = time.monotonic() + timeout_s
    streak = 0
    while time.monotonic() < deadline:
        streak = streak + 1 if _blocked(host, port, connect_timeout_s) else 0
        if streak >= consecutive:
            return True
        time.sleep(interval_s)
    return False


def split_address(address: str) -> tuple[str, int]:
    host, separator, port = address.rpartition(":")
    if not separator or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"not a host:port address: {address!r}")
    return host.strip("[]"), int(port)


# --- run ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class RunInput:
    """``run.json`` of the run's input ConfigMap, written by the backend."""

    run_id: str
    base_commit: str
    task: str
    microbox_image: str
    profiles: tuple[str, ...]
    agent_uid: int
    wall_clock_limit_ms: int
    #: The highest limits a repository config can set.
    max_limits: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_LIMITS))
    #: The agent definition's one model.
    model: str | None = None

    @classmethod
    def load(cls, path: Path) -> "RunInput":
        document = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        profiles = document["profiles"]
        if not isinstance(profiles, list) or not all(
            isinstance(p, str) for p in cast(list[object], profiles)
        ):
            raise ValueError("profiles must be a list of strings")
        values = {
            "run_id": document["run_id"],
            "base_commit": document["base_commit"],
            "task": document["task"],
            "microbox_image": document["microbox_image"],
            "agent_uid": document["agent_uid"],
            "wall_clock_limit_ms": document["wall_clock_limit_ms"],
        }
        for name in ("run_id", "base_commit", "task", "microbox_image"):
            if not isinstance(values[name], str) or not values[name]:
                raise ValueError(f"{name} must be a non-empty string")
        for name in ("agent_uid", "wall_clock_limit_ms"):
            value = values[name]
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        model = document["model"]
        if model is not None and (not isinstance(model, str) or not model):
            raise ValueError("model must be null or a non-empty string")
        max_limits = document["max_limits"]
        if (
            not isinstance(max_limits, dict)
            or set(cast(dict[str, object], max_limits)) != set(DEFAULT_LIMITS)
            or not all(type(v) is int for v in cast(dict[str, object], max_limits).values())
        ):
            raise ValueError(f"max_limits must have an integer for each of {list(DEFAULT_LIMITS)}")
        return cls(
            run_id=cast(str, values["run_id"]),
            base_commit=cast(str, values["base_commit"]),
            task=cast(str, values["task"]),
            microbox_image=cast(str, values["microbox_image"]),
            profiles=tuple(cast(list[str], profiles)),
            agent_uid=cast(int, values["agent_uid"]),
            wall_clock_limit_ms=cast(int, values["wall_clock_limit_ms"]),
            max_limits=cast(dict[str, int], max_limits),
            model=model,
        )


@dataclass
class Outcome:
    """The run's result as the runner prints it."""

    run_id: str
    events: list[dict[str, object]] = field(default_factory=lambda: [])
    patch: bytes = b""
    microbox: dict[str, object] | None = None
    #: What the repository config names; in a check box, how far each of them got.
    checks: tuple[Check, ...] = ()
    check_results: tuple[CheckResult, ...] = ()
    runner_uid: int = field(default_factory=os.getuid)

    def finish(self, status: str, exit_code: int, error: str, duration_ms: int) -> None:
        """Write ``run_finished`` as the runner: microbox did not get to write it."""
        self.record(
            "run_finished",
            status=status,
            exit_code=exit_code,
            error=error,
            duration_ms=duration_ms,
            denials=self.denial_counts(),
        )

    def record(self, event_type: str, **fields: object) -> None:
        self.events.append(
            {
                "schema_version": EVENT_SCHEMA_VERSION,
                "run_id": self.run_id,
                "ts": _now(),
                "type": event_type,
                **fields,
                "recorded_by": RECORDED_BY,
            }
        )

    def denial_counts(self) -> dict[str, int]:
        kinds = [e.get("kind") for e in self.events if e.get("type") == "denial"]
        violations = sum(1 for e in self.events if e.get("type") == "secret_violation")
        return {
            "dns": kinds.count("dns"),
            "tcp": kinds.count("tcp"),
            "secret_violation": violations,
        }

    def summary(self) -> dict[str, object]:
        finished = [e for e in self.events if e.get("type") == "run_finished"]
        if not finished:
            self.finish("internal_error", _EXIT_INTERNAL_ERROR, "microbox wrote no run_finished", 0)
            finished = [self.events[-1]]
        last = finished[-1]
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "run_id": self.run_id,
            "status": last.get("status"),
            "exit_code": last.get("exit_code"),
            "error": last.get("error"),
            "duration_ms": last.get("duration_ms"),
            "denials": last.get("denials"),
        }

    def document(self) -> dict[str, object]:
        summary = self.summary()
        return {
            "result_version": RESULT_VERSION,
            "summary": summary,
            "events": "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in self.events),
            "patch": base64.b64encode(self.patch).decode("ascii"),
            "checks": [dataclasses.asdict(check) for check in self.checks],
            "check_results": [dataclasses.asdict(result) for result in self.check_results],
            "runner": {"uid": self.runner_uid, "gid": os.getgid()},
            "confinement": confinement(),
            "microbox": self.microbox,
        }


def confinement(proc: Path = Path("/proc/self")) -> dict[str, str]:
    """The runner's own seccomp mode and AppArmor label, which microbox and msb inherit:
    evidence of the profiles libkrun runs under (T2)."""
    seccomp = ""
    with contextlib.suppress(OSError):
        for line in (proc / "status").read_text().splitlines():
            if line.startswith("Seccomp:"):
                seccomp = line.split(":", 1)[1].strip()
    apparmor = ""
    for name in ("attr/apparmor/current", "attr/current"):
        with contextlib.suppress(OSError):
            apparmor = (proc / name).read_text().strip("\x00\n ")
            break
    return {"seccomp": seccomp, "apparmor": apparmor}


def relabel(event_file: bytes, run_id: str) -> list[dict[str, object]]:
    """microbox's records with AMP's ``run_id``; microbox's own id as ``microbox_run_id``."""
    records: list[dict[str, object]] = []
    for line in event_file.decode("utf-8", errors="replace").split("\n"):
        if not line.strip():
            continue
        try:
            record = cast(object, json.loads(line))
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        record = cast(dict[str, object], record)
        microbox_id = record.get("run_id")
        record["run_id"] = run_id
        record["microbox_run_id"] = microbox_id
        records.append(record)
    return records


#: Runs next to the task and prints a dot when one of the agent user's processes has started,
#: ended or used the CPU since the last look. microbox stops a box whose agent prints nothing
#: for the length of its idle limit, and drops what is printed; so an agent that works
#: quietly goes on, and one that is stuck is still stopped (INV-40). It leaves itself and its
#: own ``sleep`` out. In /proc/<pid>/stat the CPU times are the 12th and 13th field after the
#: command's name, which stands in parentheses and can itself hold some.
_ACTIVITY = """\
self=$(exec sh -c 'echo $PPID')
last=
while :; do
  now=.
  for process in {proc}/[0-9]*; do
    [ -O "$process" ] && [ "${{process##*/}}" != "$self" ] || continue
    {{ read -r stat <"$process/stat"; }} 2>/dev/null || continue
    set -f; set -- ${{stat##*) }}; set +f
    [ "$2" = "$self" ] || now="$now ${{process##*/}}:${{12}}:${{13}}"
  done
  [ -z "$last" ] || [ "$now" = "$last" ] || printf .
  last=$now
  sleep {every_s} >/dev/null 2>&1
done"""
#: Well below the idle limit's default of 5 minutes.
ACTIVITY_EVERY_S = 20
#: How :func:`agent_command` starts the task's shell, and nothing else: by this the run log
#: tells the agent's programs from the platform's (amp_sandbox_service.processes).
TASK_SHELL = ("/bin/sh", "-c")


def agent_command(
    task: str,
    *,
    model: str | None = None,
    packages: BoxedPackages | None = None,
    every_s: float = ACTIVITY_EVERY_S,
    proc: str = "/proc",
) -> str:
    """The command microbox runs in the box: the task, with the dummy key, the forwarder and
    the agent's ``model``, and :data:`_ACTIVITY` next to it. It exits as the task does. The
    ``packages`` are installed first, without the key and the model."""
    models = (
        ""
        if model is None
        else "".join(f" {name}={shlex.quote(model)}" for name in MODEL_VARIABLES)
    )
    start = (
        f"ANTHROPIC_API_KEY={MODEL_KEY} ANTHROPIC_BASE_URL={MODEL_BASE_URL}{models}"
        f" {shlex.join([*TASK_SHELL, task])}"
    )
    end = "exit $status"
    if packages is None:
        start += "\nstatus=$?"
    else:
        start, end = packages.around(start), packages.end
    return (
        f"(\n{_ACTIVITY.format(every_s=every_s, proc=proc)}\n) </dev/null &\n"
        f"activity=$!\n{start}\nkill $activity 2>/dev/null; {end}"
    )


def limits_policy(limits: tuple[BoxLimit, ...], wall_clock_limit_ms: int) -> str:
    """``limits`` as microbox's project policy states them, and the time that microbox gives the
    task where its default is less than the run's; empty when there is nothing to state. The
    runner's own limit began earlier, so it is always the one that ends the run."""

    def text(value: str) -> str:
        # A JSON string is a TOML basic string but for DEL, which TOML wants escaped.
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

    lines = [
        f"{limit.name} = {limit.value}"
        if limit.reason is None
        else f"{limit.name} = {{ value = {limit.value}, reason = {text(limit.reason)} }}"
        for limit in limits
    ]
    if lines:
        lines = [f"# Added by AMP from {CONFIG_NAME}.", "[limits]", *lines, ""]
    if wall_clock_limit_ms > MICROBOX_WALL_CLOCK_MS:
        # A table of its own can follow a [limits] that the file has already.
        lines += [
            "# Added by AMP.",
            "[limits.wall_clock]",
            f'value = "{-(-wall_clock_limit_ms // 1000)}s"',
            'reason = "the run\'s time limit, set when it was started"',
            "",
        ]
    return "\n".join(lines)


class Runner:
    """One run, in the pod: guard, checkout, microbox with the wall-clock limit, result."""

    def __init__(
        self,
        run: RunInput,
        *,
        bundle: Path = WORKSPACE_DIR / BUNDLE_NAME,
        work_dir: Path = WORK_DIR,
        msb_dir: Path = MSB_DIR,
        microbox: str = "microbox",
        fetched: Path = PACKAGES_DIR,
        store: Path = STORE_DIR,
        forwarder: tuple[str, int] = FORWARDER,
        forwarder_ca: Path = FORWARDER_CA,
        forwarder_wait_s: float = _FORWARDER_WAIT_S,
        uid: int | None = None,
    ) -> None:
        self.run = run
        #: The UID microbox runs as: this process's (a test names another).
        self.uid = os.getuid() if uid is None else uid
        self.bundle = bundle
        self.work = work_dir
        self.msb_dir = msb_dir
        self.microbox = microbox
        self.forwarder = forwarder
        self.forwarder_ca = forwarder_ca
        self.forwarder_error = ""
        self.forwarder_wait_s = forwarder_wait_s
        self.home = work_dir / "home"
        #: The microsandbox home (MSB_HOME): kept short, see WORK_DIR.
        self.msb_home = work_dir / "msb"
        self.tmp = work_dir / "tmp"
        self.repo = work_dir / "repo"
        self.events_dir = work_dir / "out"
        self.state_dir = work_dir / "state"
        self.fetched = fetched
        self.store = store
        self.packages_folder = work_dir / "packages"
        #: What the box gets of the repository's packages; None without lockfiles.
        self.packages: BoxedPackages | None = None
        self.config = RepositoryConfig()
        #: The commit microbox starts from: the start commit, or it with the run's limits.
        self.microbox_base = run.base_commit
        #: The commit of the checkout, once there is one.
        self.start_commit: str | None = None
        self.outcome = Outcome(run.run_id, runner_uid=self.uid)
        self.started = time.monotonic()

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def execute(self) -> Outcome:
        uid = self.uid
        if uid in (self.run.agent_uid, 0):
            self.outcome.finish(
                "internal_error",
                _EXIT_INTERNAL_ERROR,
                f"microbox would run as UID {uid}, which is "
                + ("root" if uid == 0 else "the guest agent's UID")
                + "; it must run under another UID (see the spec): refused",
                self.elapsed_ms(),
            )
            return self.outcome
        try:
            self._prepare()
            self._configure()
            self.outcome.checks = self.config.checks
        except RepositoryConfigError as error:
            refused = RunStatus.POLICY_REJECTED
            self.outcome.finish(refused.label, int(refused), str(error), self.elapsed_ms())
            return self.outcome
        except (LockfileError, PackageError) as error:
            refused = RunStatus.PACKAGES_REJECTED
            self.outcome.finish(refused.label, int(refused), str(error), self.elapsed_ms())
            return self.outcome
        except (OSError, BackendError) as error:
            self.outcome.finish(
                "internal_error",
                _EXIT_INTERNAL_ERROR,
                f"the runner could not prepare the run: {error}",
                self.elapsed_ms(),
            )
            return self.outcome
        if not self._forwarder_listens():
            self.outcome.finish(
                "internal_error",
                _EXIT_INTERNAL_ERROR,
                f"the forwarder did not answer on {self.forwarder[0]}:{self.forwarder[1]}"
                f" within {int(self.forwarder_wait_s)} s ({self.forwarder_error})",
                self.elapsed_ms(),
            )
            return self.outcome
        self._microbox()
        return self.outcome

    # The steps --------------------------------------------------------------------------

    def environment(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.home),
            "MSB_HOME": str(self.msb_home),
            "TMPDIR": str(self.tmp),
            "LANG": "C.UTF-8",
        }

    def _prepare(self) -> None:
        for directory in (
            self.home, self.msb_home, self.tmp, self.repo, self.events_dir, self.state_dir,
        ):  # fmt: skip
            directory.mkdir(parents=True, exist_ok=True)
        # microsandbox looks for its runtime pair in its home (MSB_HOME).
        if self.msb_dir.exists():
            home = self.msb_home
            for sub in ("bin", "lib"):
                (home / sub).mkdir(parents=True, exist_ok=True)
                for item in sorted((self.msb_dir / sub).iterdir()):
                    link = home / sub / item.name
                    if not link.is_symlink():
                        link.symlink_to(item)
        unpack_start_commit(
            self.bundle, self.run.base_commit, git_dir=self.repo / ".git", work_tree=self.repo
        )
        self.start_commit = head_commit(self.repo / ".git")

    def _configure(self) -> None:
        """Read what the start commit says about its run, before anything of it has started.
        Raises :class:`RepositoryConfigError`."""
        git_dir, start = self.repo / ".git", self.run.base_commit
        policy = read_microbox_policy(git_dir, start)
        self.config = read_repository_config(git_dir, start) or RepositoryConfig()
        check_limits(self.config, self.run.max_limits)
        self._take_packages(self.config)
        added = limits_policy(self.config.limits, self.run.wall_clock_limit_ms)
        if not added:
            return
        # microbox has no option for limits: it reads them from the project policy of the
        # commit it starts from. So it gets a commit that is the start commit with that policy,
        # made here and gone with the pod.
        if policy.sets_limits and self.config.limits:
            raise RepositoryConfigError(
                f"{MICROBOX_POLICY} sets limits too; keep them in one of the two files"
            )
        if policy.sets_wall_clock:
            return  # The repository's own holds too.
        content = f"{policy.text}\n{added}"
        try:
            tomllib.loads(content)
        except ValueError as error:
            raise RepositoryConfigError(
                "it cannot take the run's time limit of more than 30 minutes: write its limits"
                " as a [limits] table",
                MICROBOX_POLICY,
            ) from error
        self.microbox_base = commit_with_files(
            git_dir, self.repo, start, {MICROBOX_POLICY: content.encode()}
        )

    def _take_packages(self, config: RepositoryConfig) -> None:
        """Copy the packages that the start commit's lockfiles name out of the fetched ones."""
        if not config.lockfiles:
            return
        git_dir, start = self.repo / ".git", self.run.base_commit
        lockfiles = read_lockfiles(git_dir, start, config, max_bytes=MAX_LOCKFILES_BYTES)
        if not self.fetched.is_dir():
            raise BackendError(NOT_FETCHED)
        prepare_folder(
            locked_packages(lockfiles, config.versions),
            config.lockfiles,
            self.fetched,
            self.packages_folder,
        )
        self.packages = BoxedPackages()

    def _forwarder_listens(self) -> bool:
        """The forwarder answers: a TLS handshake as the runtime makes it, verified for the
        host-service name against the forwarder's CA (a plain connection where there is no
        CA, in T1). A plain connection would be a failed handshake in the forwarder's log."""
        context: ssl.SSLContext | None = None
        if self.forwarder_ca.exists():
            context = ssl.create_default_context(cafile=str(self.forwarder_ca))
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.set_alpn_protocols(["http/1.1"])
        deadline = time.monotonic() + self.forwarder_wait_s
        while True:
            try:
                with socket.create_connection(self.forwarder, timeout=2) as connection:
                    if context is not None:
                        context.wrap_socket(connection, server_hostname=FORWARDER_NAME).close()
                return True
            except OSError as error:
                self.forwarder_error = f"{type(error).__name__}: {error}"
            if time.monotonic() > deadline:
                return False
            time.sleep(0.5)

    def _task(self) -> str:
        return agent_command(self.run.task, model=self.run.model, packages=self.packages)

    def _profiles(self) -> tuple[str, ...]:
        return self.run.profiles

    def microbox_command(self) -> list[str]:
        command = [
            self.microbox,
            "run",
            "--task",
            self._task(),
        ]
        for profile in self._profiles():
            command += ["--profile", profile]
        for toolchain in self.config.toolchains:
            command += ["--toolchain", str(toolchain)]
        if self.packages is not None:
            command += ["--packages", str(self.packages_folder)]
        return [
            *command,
            "--base", self.microbox_base,
            "--image", self.run.microbox_image,
            "--store", str(self.store),
            "--events-dir", str(self.events_dir),
            "--state-dir", str(self.state_dir),
            "--json",
        ]  # fmt: skip

    def _microbox(self) -> None:
        """Run the box, and again when a signature check did not finish: nothing of the task
        has run then."""
        for start in range(1, _BOX_STARTS + 1):
            why = self._one_box()
            if why is None or start == _BOX_STARTS:
                return
            print(
                f"start {start} of {_BOX_STARTS} of the box failed, trying again: {why}",
                file=sys.stderr,
            )
            for written in self.events_dir.glob("*.jsonl"):
                written.unlink()
            self.outcome.events, self.outcome.microbox = [], None

    def _one_box(self) -> str | None:
        """Run microbox once. Why it is worth another start, or None."""
        if self._stopped():
            self._finish_stopped()
            return None
        process = subprocess.Popen(  # noqa: S603 - microbox with arguments built here
            self.microbox_command(),
            cwd=self.repo,
            env=self.environment(),
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        while True:
            left_s = max(0, self.run.wall_clock_limit_ms - self.elapsed_ms()) / 1000
            try:
                stdout, _ = process.communicate(timeout=min(left_s, _LOOK_EVERY_S))
                break
            except subprocess.TimeoutExpired:
                if self._stopped():
                    self._end_box(process)
                    return None
                if left_s <= _LOOK_EVERY_S:
                    self._end_box(process, limit_ms=self.run.wall_clock_limit_ms)
                    return None
        summary = _json_object(stdout)
        self.outcome.microbox = {"exit_code": process.returncode, "summary": summary}
        events_file = summary.get("events_file") if summary else None
        self.outcome.events = self._relabel(self._read_events(events_file))
        patch_file = summary.get("patch_file") if summary else None
        if isinstance(patch_file, str) and summary and summary.get("status") == "succeeded":
            self._take_patch(self._resolve(patch_file))
        if not any(e.get("type") == "run_finished" for e in self.outcome.events):
            self.outcome.finish(
                "internal_error",
                _EXIT_INTERNAL_ERROR,
                f"microbox exited {process.returncode} without a run_finished event",
                self.elapsed_ms(),
            )
        return _timed_out(self.outcome.events)

    def _take_patch(self, patch: Path) -> None:
        """Keep the box's patch, which must be one against the run's start commit."""
        start = self.run.base_commit
        problem = self._package_problem(patch)
        if problem is not None:
            self._end_instead(RunStatus.PACKAGES_REJECTED, problem_message(problem))
            return
        if self.microbox_base == start or patch_applies(self.repo / ".git", start, patch):
            self.outcome.patch = patch.read_bytes()
            return
        self._end_instead(
            RunStatus.PATCH_REJECTED,
            f"the patch does not apply to the start commit: the agent changed {MICROBOX_POLICY},"
            " to which AMP had added the run's limits",
        )

    def _package_problem(self, patch: Path) -> bytes | None:
        """What ended the box because of a package, if something did."""
        if self.packages is None:
            return None
        try:
            return read_patched_file(
                self.repo / ".git",
                self.microbox_base,
                patch,
                self.packages.report,
                max_bytes=MAX_PROBLEM_BYTES,
            )
        except BackendError:
            return None  # Not a patch that AMP's own script has made.

    def _end_instead(self, status: RunStatus, error: str) -> None:
        """The run ends with ``status``, although microbox was content."""
        self.outcome.events = [e for e in self.outcome.events if e.get("type") != "run_finished"]
        self.outcome.finish(status.label, int(status), error, self.elapsed_ms())

    def _relabel(self, event_file: bytes) -> list[dict[str, object]]:
        """:func:`relabel`; ``run_started`` says which commit was checked out for the box, as
        ``start_commit``; and the policy's commit is the run's start commit, with the one AMP
        made of it for microbox as ``microbox_commit``."""
        records = relabel(event_file, self.run.run_id)
        for record in records:
            if record.get("type") == "run_started":
                record["start_commit"] = self.start_commit
        if self.microbox_base != self.run.base_commit:
            for record in records:
                policy = record.get("policy")
                if isinstance(policy, dict):
                    cast(dict[str, object], policy)["project_policy"] = {
                        "commit": self.run.base_commit,
                        "microbox_commit": self.microbox_base,
                    }
        return records

    def _stopped(self) -> bool:
        return self.bundle.with_name(STOP_NAME).exists()

    def _finish_stopped(self) -> None:
        self.outcome.finish(
            "internal_error", _EXIT_INTERNAL_ERROR, STOPPED_MESSAGE, self.elapsed_ms()
        )

    def _end_box(self, process: "subprocess.Popen[bytes]", *, limit_ms: int | None = None) -> None:
        """End microbox and its box: at the wall-clock limit ``limit_ms``, or because the run
        is stopped."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        _wait_until_gone(process.pid)
        # Destroys every box this state directory knows, running or left over (INV-41).
        stopped = subprocess.run(  # noqa: S603 - microbox with fixed arguments
            [self.microbox, "stop", "--all", "--state-dir", str(self.state_dir), "--json"],
            cwd=self.repo,
            env=self.environment(),
            capture_output=True,
            timeout=_STOP_TIMEOUT_S,
            check=False,
        )
        self.outcome.microbox = {
            "exit_code": None,
            "stop_all": {"exit_code": stopped.returncode, "result": _json_object(stopped.stdout)},
        }
        written = sorted(self.events_dir.glob("*.jsonl"))
        if written:
            records = self._relabel(written[0].read_bytes())
            # A record microbox did not finish writing when it was killed is dropped.
            self.outcome.events = [e for e in records if e.get("type") != "run_finished"]
        error = STOPPED_MESSAGE
        if limit_ms is not None:
            self.outcome.record("limit_reached", limit="wall_clock", limit_ms=limit_ms)
            error = (
                f"the sandbox service's wall-clock limit of {limit_ms} ms (box setup included)"
                " was reached; the box was stopped"
            )
        if stopped.returncode != 0:
            self.outcome.finish(
                "internal_error",
                _EXIT_INTERNAL_ERROR,
                f"{error}, but microbox stop --all exited {stopped.returncode}:"
                f" {_stop_reason(stopped)}",
                self.elapsed_ms(),
            )
        elif limit_ms is None:
            self._finish_stopped()
        else:
            self.outcome.finish("limit_reached", _EXIT_LIMIT_REACHED, error, self.elapsed_ms())

    def _resolve(self, path: str) -> Path:
        candidate = Path(path)
        return candidate if candidate.is_absolute() else self.repo / candidate

    def _read_events(self, events_file: object) -> bytes:
        if isinstance(events_file, str):
            with contextlib.suppress(OSError):
                return self._resolve(events_file).read_bytes()
        written = sorted(self.events_dir.glob("*.jsonl"))
        return written[0].read_bytes() if written else b""


def _timed_out(events: list[dict[str, object]]) -> str | None:
    """Why the box of these events did not start, when that was cosign's wait."""
    for record in events:
        error = record.get("error")
        if (
            record.get("type") == "run_finished"
            and record.get("status") in _REJECTED
            and isinstance(error, str)
            and _TIMED_OUT in error
        ):
            return error
    return None


def _wait_until_gone(group: int) -> None:
    """Wait until the killed process group ``group`` has no process left, for
    :data:`_GONE_TIMEOUT_S` at most.

    A killed box takes some time to give back its memory, the longer the more it has used. Until
    then its first thread has ended while another still holds the box's lock, and microsandbox
    refuses to destroy such a box: "cannot prove runtime ownership". microbox tries such a box
    again for up to 10 s by itself."""
    deadline = time.monotonic() + _GONE_TIMEOUT_S
    while time.monotonic() < deadline:
        # As the pod's first process, the runner is the box's parent once microbox is gone: an
        # ended process is there until its parent asks for it.
        with contextlib.suppress(ChildProcessError):
            os.waitpid(-group, os.WNOHANG)
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass  # Still there.
        time.sleep(0.01)


def _stop_reason(stopped: "subprocess.CompletedProcess[bytes]") -> str:
    """Why ``microbox stop --all`` failed, as one short line: what it says of each box, otherwise
    the start of its stderr. It gets no secret and names boxes and paths only."""
    failed = (_json_object(stopped.stdout) or {}).get("failed")
    errors = [
        str(cast(dict[str, object], box).get("error"))
        for box in (cast(list[object], failed) if isinstance(failed, list) else [])
        if isinstance(box, dict)
    ]
    text = "; ".join(errors) or stopped.stderr.decode("utf-8", errors="replace")
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text[:_MAX_STOP_REASON] or "it gave no reason"


def _json_object(raw: bytes) -> dict[str, object] | None:
    for line in reversed(raw.decode("utf-8", errors="replace").split("\n")):
        with contextlib.suppress(ValueError):
            value = cast(object, json.loads(line))
            if isinstance(value, dict):
                return cast(dict[str, object], value)
    return None


def result_line(document: dict[str, object]) -> str:
    return RESULT_MARKER + base64.b64encode(json.dumps(document).encode()).decode("ascii")


def parse_result(log: str) -> dict[str, object] | None:
    """The result document from a container log, or ``None`` when there is none."""
    for line in reversed(log.splitlines()):
        if line.startswith(RESULT_MARKER):
            try:
                value = cast(object, json.loads(base64.b64decode(line[len(RESULT_MARKER) :])))
            except ValueError:
                return None
            return cast(dict[str, object], value) if isinstance(value, dict) else None
    return None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="amp-microvm-runner")
    commands = parser.add_subparsers(dest="command", required=True)
    gate = commands.add_parser("gate", help="wait until the pod's NetworkPolicy is enforced")
    gate.add_argument("--canary", required=True, help="host:port every run pod is denied")
    gate.add_argument("--timeout", type=float, default=120.0, help="seconds")
    run = commands.add_parser("run", help="run microbox for the run in --input")
    run.add_argument("--input", type=Path, default=INPUT_DIR)
    run.add_argument("--bundle", type=Path, default=WORKSPACE_DIR / BUNDLE_NAME)
    run.add_argument("--work", type=Path, default=WORK_DIR)
    commands.add_parser("fetch", help="download the packages that the lockfiles name")
    commands.add_parser("check", help="run the start commit's checks on the agent's patch")
    store = commands.add_parser("store", help="put the signed images and toolchains into the store")
    store.add_argument("--store", type=Path, default=STORE_DIR)
    store.add_argument("--image", action="append", default=[], help="a box image's name")
    store.add_argument("--toolchain", action="append", default=[], help="name@version")
    args = parser.parse_args(argv)
    if args.command == "gate":
        if wait_for_policy(args.canary, timeout_s=args.timeout):
            print(f"the pod's NetworkPolicy is enforced: {args.canary} is blocked", flush=True)
            return
        message = (
            f"the pod's NetworkPolicy is not enforced: {args.canary} was still reachable"
            f" after {int(args.timeout)} s; the run does not start"
        )
        with contextlib.suppress(OSError):
            Path("/dev/termination-log").write_text(message)
        raise SystemExit(message)
    if args.command == "fetch":
        print(result_line(run_fetch()), flush=True)
        return
    if args.command == "store":
        try:
            fill(args.store, args.image, args.toolchain)
        except StoreError as error:
            raise SystemExit(f"amp-microvm-runner: {error}") from error
        return
    if args.command == "check":
        from amp_sandbox.check_runner import CheckRunner  # which builds on this module

        print(result_line(CheckRunner(_load(INPUT_DIR)).execute().document()), flush=True)
        return
    outcome = Runner(_load(args.input), bundle=args.bundle, work_dir=args.work).execute()
    print(result_line(outcome.document()), flush=True)


def _load(directory: Path) -> RunInput:
    try:
        return RunInput.load(directory / "run.json")
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"amp-microvm-runner: unusable run input: {error}") from error


if __name__ == "__main__":
    main()
