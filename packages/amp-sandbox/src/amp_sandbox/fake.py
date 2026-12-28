"""A fake SandboxBackend for T1: real processes and git, simulated isolation.

Each sandbox is a temporary directory. ``start`` checks out the workspace at the
base commit, with git's own data kept outside the agent's directory, as
agent-microbox keeps its baseline. ``exec`` runs the task with ``/bin/sh -c`` as a
child process with a scrubbed environment: the model key is the dummy, and every
HTTP(S) proxy variable points at a deny-all proxy owned by the sandbox, which
answers 403 and records a ``denial`` event, as microbox's runtime denies a host
without an allow rule. ``collect`` returns ``git diff --binary`` against the base commit
and an event file in agent-microbox's schema. A check box is made the same way, without the
model key, and runs the same script as in full mode.

It is not a security boundary: the process runs on this host as this user, and a
task that ignores the proxy variables is not stopped. It simulates the boundary's
observable behaviour for well-behaved tools, which is what the contract suite needs.
"""

import contextlib
import json
import os
import shlex
import shutil
import signal
import socketserver
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from amp_sandbox.backend import (
    DUMMY_MODEL_KEY,
    EVENT_SCHEMA_VERSION,
    STOPPED_MESSAGE,
    BackendError,
    CheckResult,
    DenialCounts,
    ExecResult,
    PackagesId,
    RunOutputs,
    RunRefusedError,
    RunRequest,
    RunStatus,
    RunSummary,
    SandboxGoneError,
    SandboxId,
)
from amp_sandbox.checks import BoxedChecks, check_seconds
from amp_sandbox.lockfiles import MAX_LOCKFILES_BYTES, LockfileError, locked_packages
from amp_sandbox.package_fetch import Downloads, HttpsDownloads, PackageError, fetch_packages
from amp_sandbox.package_folder import (
    NOT_FETCHED,
    BoxedPackages,
    prepare_folder,
    problem_message,
)
from amp_sandbox.repository_config import (
    RepositoryConfig,
    RepositoryConfigError,
    Toolchain,
    read_lockfiles,
    read_repository_config,
)
from amp_sandbox.workspace import (
    TooMuchMemoryError,
    start_commit_objects,
    unpack_start_commit,
    workspace_bundle,
)


def _now(precision: str = "milli") -> str:
    timespec = "microseconds" if precision == "micro" else "milliseconds"
    return datetime.now(UTC).isoformat(timespec=timespec).replace("+00:00", "Z")


class _DenyAllProxy(socketserver.ThreadingTCPServer):
    """An HTTP proxy on loopback that refuses every request and reports the host."""

    daemon_threads = True

    def __init__(self, on_denial: "_DenialSink") -> None:
        self.on_denial = on_denial
        super().__init__(("127.0.0.1", 0), _DenyHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host!s}:{port!s}"


class _DenialSink:
    def __init__(self, box: "_Sandbox") -> None:
        self._box = box

    def __call__(self, host: str) -> None:
        self._box.record_denial(host)


class _DenyHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        proxy = self.server
        assert isinstance(proxy, _DenyAllProxy)  # noqa: S101 - only _DenyAllProxy uses it
        self.connection.settimeout(5)
        try:
            request_line = self.rfile.readline(8192).decode("latin-1")
        except (TimeoutError, OSError):
            return
        host = _requested_host(request_line)
        if host:
            proxy.on_denial(host)
        self.wfile.write(
            b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )


def _requested_host(request_line: str) -> str | None:
    """The host of ``CONNECT host:port`` or of an absolute-form ``GET http://host/``."""
    parts = request_line.split()
    if len(parts) != 3:
        return None
    method, target, _ = parts
    if method == "CONNECT":
        authority = target
    elif "://" in target:
        authority = target.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1]
    else:
        return None
    if authority.startswith("["):
        return authority[1:].split("]", 1)[0] or None
    return authority.rsplit(":", 1)[0] if ":" in authority else authority or None


@dataclass
class _Sandbox:
    request: RunRequest
    root: Path
    started: float
    limit_s: float
    events: list[dict[str, object]] = field(default_factory=lambda: [])
    config: RepositoryConfig = field(default_factory=RepositoryConfig)
    #: Set in a check box.
    checks: BoxedChecks | None = None
    packages: BoxedPackages | None = None
    exec_result: ExecResult | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    process: subprocess.Popen[bytes] | None = None
    stopped: bool = False
    destroyed: bool = False

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def git_dir(self) -> Path:
        return self.root / "baseline.git"

    def record_denial(self, host: str) -> None:
        self.record("denial", kind="dns", destination=host, observed_at=_now(precision="micro"))

    def denial_counts(self) -> DenialCounts:
        with self.lock:
            kinds = [e.get("kind") for e in self.events if e["type"] == "denial"]
        return DenialCounts(dns=kinds.count("dns"), tcp=kinds.count("tcp"), secret_violation=0)

    def record(self, event_type: str, **fields: object) -> None:
        with self.lock:
            self.events.append(
                {
                    "schema_version": EVENT_SCHEMA_VERSION,
                    "run_id": self.request.run_id,
                    "ts": _now(),
                    "type": event_type,
                    **fields,
                }
            )


def _kill(process: subprocess.Popen[bytes]) -> None:
    """Kill the task and everything it started, and reap it. What it started can be in a process
    group of its own (`timeout` makes one), but stays in the task's session."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    while members := _session(process.pid):
        for pid in members:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.01)


def _session(leader: int) -> list[int]:
    """The processes of the session that ``leader`` began, without those that have ended."""
    members: list[int] = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            # After the command's name, which can hold anything: state, parent, group, session.
            state, _, _, session = stat.read_text(errors="replace").rpartition(")")[2].split()[:4]
            if int(session) == leader and state not in "ZX":
                members.append(int(stat.parent.name))
    return members


_PROXY_VARIABLES = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


class FakeBackend:
    """A SandboxBackend made of temporary directories and child processes."""

    #: As in full mode.
    max_bundle_bytes = 100 * 1024 * 1024
    why_no_process_recorder: str | None = None

    def __init__(
        self,
        *,
        model_credential: str,
        wall_clock_limit_s: float,
        toolchains: Mapping[Toolchain, Path] | None = None,
        downloads: Downloads | None = None,
    ) -> None:
        #: What a repository config can name, each with its directory of programs.
        self._toolchains = dict(toolchains or {})
        # Held the way the key proxy holds it: never given to a sandbox.
        self._model_credential = model_credential
        self.wall_clock_limit_s = wall_clock_limit_s
        self._sandboxes: dict[SandboxId, _Sandbox] = {}
        self._downloads = downloads or HttpsDownloads()
        self._packages: dict[PackagesId, Path] = {}
        self._lock = threading.Lock()

    def fetch_packages(self, request: RunRequest) -> PackagesId | None:
        commit = request.base_commit
        try:
            with (
                workspace_bundle(request, self.max_bundle_bytes) as bundle,
                start_commit_objects(bundle, commit, stopped=request.stopped) as git_dir,
            ):
                config = self._config(git_dir, commit)
                lockfiles = self._lockfiles(git_dir, commit, config)
        except TooMuchMemoryError:
            return None  # The run goes on, and ends if it turns out to need packages.
        if not lockfiles:
            return None

        def check() -> None:
            if request.stopped.is_set():
                raise SandboxGoneError("stopped while the packages were fetched")

        directory = Path(tempfile.mkdtemp(prefix="amp-fake-packages-"))
        try:
            packages = locked_packages(lockfiles, config.versions)
            fetch_packages(packages, directory, self._downloads, check=check)
        except (LockfileError, PackageError) as error:
            shutil.rmtree(directory)
            raise RunRefusedError(RunStatus.PACKAGES_REJECTED, str(error)) from error
        except BaseException:
            shutil.rmtree(directory)
            raise
        found = PackagesId(directory.name)
        self._packages[found] = directory
        return found

    def remove_packages(self, packages: PackagesId) -> None:
        directory = self._packages.pop(packages, None)
        if directory is not None:
            shutil.rmtree(directory)

    def start(self, request: RunRequest) -> SandboxId:
        sandbox_id = SandboxId(f"fake-{uuid.uuid4().hex}")
        root = Path(tempfile.mkdtemp(prefix="amp-fake-sandbox-"))
        limit_s = request.time_limit_s or self.wall_clock_limit_s
        box = _Sandbox(request=request, root=root, started=time.monotonic(), limit_s=limit_s)
        try:
            self._check_out(box)
            box.config = self._config(box.git_dir, request.base_commit)
            box.packages = self._put_packages(box)
            if request.patch is not None:
                box.checks = self._put_checks(box, request.patch)
        except (BackendError, OSError):
            shutil.rmtree(root, ignore_errors=True)
            raise
        policy: dict[str, object] = {
            "profiles": ["offline"] if request.patch is not None else list(request.agent.profiles),
            "project_policy": {"commit": request.base_commit},
            "egress_allow": [],
            "tls_interception": False,
            "secrets": [],
        }
        # Like microbox: only when something set them. No limit is enforced here.
        if box.config.toolchains:
            policy["toolchains"] = [
                {"name": t.name, "version": t.version, "origin": "caller"}
                for t in box.config.toolchains
            ]
        if box.config.limits:
            policy["limits"] = [
                {"limit": e.name, "value": e.value, "reason": e.reason, "origin": "project"}
                for e in box.config.limits
            ]
        box.record(
            "run_started",
            policy=policy,
            image=request.agent.image,
        )
        with self._lock:
            self._sandboxes[sandbox_id] = box
        return sandbox_id

    def exec(self, sandbox: SandboxId) -> ExecResult:
        box = self._get(sandbox)
        proxy = _DenyAllProxy(_DenialSink(box))
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        home = box.root / "home"
        home.mkdir(exist_ok=True)
        programs = [str(self._toolchains[toolchain]) for toolchain in box.config.toolchains]
        env = {
            "PATH": os.pathsep.join([*programs, os.environ.get("PATH", "/usr/bin:/bin")]),
            "HOME": str(home),
            **{name: proxy.url for name in _PROXY_VARIABLES},
        }
        if box.checks is None:
            command = ("/bin/sh", "-c", box.request.task)
            if box.packages is not None:
                task = box.packages.around(shlex.join(command))
                command = ("/bin/sh", "-c", f"{task}\n{box.packages.end}")
            env["ANTHROPIC_API_KEY"] = DUMMY_MODEL_KEY
        else:
            command = box.checks.script(check_seconds(box.limit_s))
        try:
            with box.lock:
                if box.destroyed:
                    raise SandboxGoneError(f"sandbox {sandbox} was destroyed")
                box.process = subprocess.Popen(  # noqa: S603 - the task runs in the sandbox
                    command,
                    cwd=box.workspace,
                    env=env,
                    start_new_session=True,
                )
            process = box.process
            try:
                exit_code: int | None = process.wait(timeout=box.limit_s)
                limit_reached = False
            except subprocess.TimeoutExpired:
                _kill(process)
                exit_code, limit_reached = None, True
        finally:
            proxy.shutdown()
            proxy.server_close()
        if box.destroyed:
            raise SandboxGoneError(f"sandbox {sandbox} was destroyed during exec")
        if box.stopped:
            exit_code, limit_reached = None, False
        if limit_reached:
            box.record("limit_reached", limit="wall_clock", limit_ms=int(box.limit_s * 1000))
        box.exec_result = ExecResult(exit_code=exit_code, limit_reached=limit_reached)
        return box.exec_result

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        box = self._get(sandbox)
        result = box.exec_result
        if result is None:
            raise BackendError(f"sandbox {sandbox} has not run its task")
        patch = b""
        results: tuple[CheckResult, ...] = ()
        if box.stopped:
            status, error = RunStatus.INTERNAL_ERROR, STOPPED_MESSAGE
        elif result.limit_reached:
            status = RunStatus.LIMIT_REACHED
            error = f"wall-clock limit of {int(box.limit_s * 1000)} ms reached"
        elif (problem := self._problem(box)) is not None:
            status, error = RunStatus.PACKAGES_REJECTED, problem_message(problem)
        elif result.exit_code != 0:
            status = RunStatus.AGENT_FAILED
            error = f"the agent exited with code {result.exit_code}"
        else:
            status, error = RunStatus.SUCCEEDED, None
            # Like microbox: a patch is collected only after the agent exited 0.
            if box.checks is None:
                patch = self._diff(box)
            else:
                report = (box.workspace / box.checks.report).read_bytes()
                results = box.checks.results(report)
        summary = RunSummary(
            run_id=box.request.run_id,
            status=status,
            error=error,
            duration_ms=int((time.monotonic() - box.started) * 1000),
            denials=box.denial_counts(),
        )
        finished = summary.to_json()
        del finished["schema_version"], finished["run_id"]
        if error is None:
            del finished["error"]
        box.record("run_finished", **finished)
        with box.lock:
            events = b"".join(json.dumps(event).encode() + b"\n" for event in box.events)
        return RunOutputs(
            patch=patch,
            events=events,
            summary=summary,
            checks=box.config.checks,
            check_results=results,
        )

    def stop(self, sandbox: SandboxId) -> None:
        box = self._get(sandbox)
        with box.lock:
            if box.exec_result is not None:
                return
            if box.process is None:
                raise BackendError(f"sandbox {sandbox} has not begun its task")
            box.stopped = True
        _kill(box.process)

    def destroy(self, sandbox: SandboxId) -> None:
        with self._lock:
            box = self._sandboxes.pop(sandbox, None)
        if box is None:
            return
        with box.lock:
            box.destroyed = True
            process = box.process
        if process is not None:
            _kill(process)
        shutil.rmtree(box.root, ignore_errors=True)

    def live(self) -> frozenset[SandboxId]:
        with self._lock:
            return frozenset(self._sandboxes)

    def _get(self, sandbox: SandboxId) -> _Sandbox:
        with self._lock:
            box = self._sandboxes.get(sandbox)
        if box is None:
            raise SandboxGoneError(f"sandbox {sandbox} does not exist")
        return box

    def _check_out(self, box: _Sandbox) -> None:
        box.workspace.mkdir()
        with workspace_bundle(box.request, self.max_bundle_bytes) as bundle:
            unpack_start_commit(
                bundle,
                box.request.base_commit,
                git_dir=box.git_dir,
                work_tree=box.workspace,
                stopped=box.request.stopped,
            )

    def _config(self, git_dir: Path, commit: str) -> RepositoryConfig:
        """What the start commit's repository config asks for, if it is on offer."""
        try:
            config = read_repository_config(git_dir, commit)
        except RepositoryConfigError as error:
            raise RunRefusedError(RunStatus.POLICY_REJECTED, str(error)) from error
        config = config or RepositoryConfig()
        for toolchain in config.toolchains:
            if toolchain not in self._toolchains:
                available = ", ".join(sorted(map(str, self._toolchains))) or "none"
                raise RunRefusedError(
                    RunStatus.TOOLCHAIN_REJECTED,
                    f"toolchain `{toolchain}` is not available (available: {available})",
                )
        return config

    def _lockfiles(self, git_dir: Path, commit: str, config: RepositoryConfig) -> dict[str, bytes]:
        try:
            return read_lockfiles(git_dir, commit, config, max_bytes=MAX_LOCKFILES_BYTES)
        except RepositoryConfigError as error:
            raise RunRefusedError(RunStatus.POLICY_REJECTED, str(error)) from error

    def _put_packages(self, box: _Sandbox) -> BoxedPackages | None:
        """Copy the run's fetched packages into the box."""
        if not box.config.lockfiles:
            return None
        directory = self._packages.get(box.request.packages or PackagesId(""))
        if directory is None:
            raise BackendError(NOT_FETCHED)
        lockfiles = self._lockfiles(box.git_dir, box.request.base_commit, box.config)
        folder = box.root / "packages"
        try:
            packages = locked_packages(lockfiles, box.config.versions)
            prepare_folder(packages, box.config.lockfiles, directory, folder)
        except (LockfileError, PackageError) as error:
            raise RunRefusedError(RunStatus.PACKAGES_REJECTED, str(error)) from error
        return BoxedPackages(str(folder))

    def _problem(self, box: _Sandbox) -> bytes | None:
        if box.packages is None or box.checks is not None:
            return None
        try:
            return (box.workspace / box.packages.report).read_bytes()
        except FileNotFoundError:
            return None

    def _put_checks(self, box: _Sandbox, patch: bytes) -> BoxedChecks:
        """Make ``box`` a check box: the start commit with ``patch``, and its checks."""
        file = box.root / "agent.patch"
        file.write_bytes(patch)
        checks = BoxedChecks(box.config.checks, box.packages)
        checks.commit(box.git_dir, box.workspace, box.request.base_commit, file, policy=b"")
        return checks

    def _diff(self, box: _Sandbox) -> bytes:
        """``git diff --binary`` of everything in the workspace against the base commit."""
        self._git(box, "add", "--all", "--", ".")
        return self._git(
            box,
            "diff",
            "--cached",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            box.request.base_commit,
        )

    def _git(self, box: _Sandbox, *args: str) -> bytes:
        location = ["--git-dir", str(box.git_dir), "--work-tree", str(box.workspace)]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1"}
        env["HOME"] = str(box.root)
        done = subprocess.run(  # noqa: S603 - fixed git arguments
            [  # noqa: S607
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "protocol.ext.allow=never",
                *location,
                *args,
            ],
            cwd=box.root,
            env=env,
            capture_output=True,
            check=False,
        )
        if done.returncode != 0:
            raise BackendError(f"git {args[0]} failed: {done.stderr.decode(errors='replace')}")
        return done.stdout
