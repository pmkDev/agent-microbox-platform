"""Reads untrusted lockfiles for the sandbox service, in a process of its own (ADR-0020).

A lockfile can take many times its size in memory once it is read, and the service holds every
run. So :func:`read_apart` has :func:`amp_sandbox.lockfiles.locked_packages` run in a child
process that has limited memory and time and nothing of the service's environment, one at a
time. In full mode the run pod reads them itself.
"""

import contextlib
import dataclasses
import json
import os
import resource
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Mapping
from typing import cast

from amp_sandbox.backend import BackendError, SandboxGoneError
from amp_sandbox.lockfiles import LockedPackage, LockfileError, locked_packages

#: Of the sandbox service's 512 MiB. The largest lockfiles there may be need less
#: (``test_lockfile_reader.py``); only one made for it needs more.
MAX_MEMORY_MIB = 256
MAX_SECONDS = 60.0
_POLL_S = 0.2
#: How the child ends when its memory was not enough.
_OUT_OF_MEMORY = 3
_TOO_MUCH = f"reading the lockfiles takes more than {MAX_MEMORY_MIB} MiB of memory"

_one_at_a_time = threading.Lock()


def read_apart(
    lockfiles: Mapping[str, bytes], toolchains: Mapping[str, str], stopped: threading.Event
) -> list[LockedPackage]:
    """As :func:`~amp_sandbox.lockfiles.locked_packages`. Raises :class:`LockfileError` also for
    lockfiles that take too much memory or time, :class:`SandboxGoneError` once ``stopped``, and
    :class:`BackendError` when the child fails for any other reason."""
    if not lockfiles:
        return []
    with _turn(stopped):
        code, answer, errors = _run(_request(lockfiles, toolchains), stopped)
    # The kernel kills it when the service's own memory is used up.
    if code in (_OUT_OF_MEMORY, -signal.SIGKILL):
        raise LockfileError(_TOO_MUCH)
    if code != 0:
        why = errors.decode(errors="replace")[-500:].strip()
        raise BackendError(f"the lockfiles' reader ended with exit code {code}: {why}")
    document = cast(dict[str, object], json.loads(answer))
    if (error := document.get("error")) is not None:
        raise LockfileError(str(error))
    return [LockedPackage(*fields) for fields in cast(list[list[str]], document["packages"])]


def _request(lockfiles: Mapping[str, bytes], toolchains: Mapping[str, str]) -> bytes:
    header = {
        "files": [[path, len(content)] for path, content in lockfiles.items()],
        "toolchains": dict(toolchains),
    }
    return b"".join([json.dumps(header).encode(), b"\n", *lockfiles.values()])


@contextlib.contextmanager
def _turn(stopped: threading.Event) -> Generator[None]:
    while not _one_at_a_time.acquire(timeout=_POLL_S):
        _go_on(stopped)
    try:
        _go_on(stopped)
        yield
    finally:
        _one_at_a_time.release()


def _run(request: bytes, stopped: threading.Event) -> tuple[int, bytes, bytes]:
    end = time.monotonic() + MAX_SECONDS
    # The child finds modules where this process does; -P: and not also in the working directory.
    command = [sys.executable, "-P", "-s", "-m", "amp_sandbox.lockfile_reader"]
    environment = {"PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    with subprocess.Popen(  # noqa: S603 - this module
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
    ) as child:
        try:
            rest: bytes | None = request
            while True:
                try:
                    # Python takes the input with the first call only, and goes on sending it.
                    given, rest = rest, None
                    answer, errors = child.communicate(given, timeout=_POLL_S)
                    return child.returncode, answer, errors
                except subprocess.TimeoutExpired:
                    _go_on(stopped)
                    if time.monotonic() > end:
                        raise LockfileError(
                            f"reading the lockfiles takes more than {MAX_SECONDS:.0f} seconds"
                        ) from None
        finally:
            child.kill()


def _go_on(stopped: threading.Event) -> None:
    if stopped.is_set():
        raise SandboxGoneError("stopped while the lockfiles were read")


def main() -> None:
    """The child: the request on stdin, the packages or the error on stdout."""
    limit = MAX_MEMORY_MIB * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
    header = json.loads(sys.stdin.buffer.readline())
    files = {path: sys.stdin.buffer.read(size) for path, size in header["files"]}
    try:
        packages = locked_packages(files, header["toolchains"])
        answer = {"packages": [dataclasses.astuple(package) for package in packages]}
    except LockfileError as error:
        answer = {"error": str(error)}
    json.dump(answer, sys.stdout)


if __name__ == "__main__":
    try:
        main()
    except MemoryError:
        sys.exit(_OUT_OF_MEMORY)
