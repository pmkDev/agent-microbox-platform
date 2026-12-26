"""Driving a run through a SandboxBackend: destroy on every exit path, and at once when the run
is stopped."""

import dataclasses
import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager

from amp_sandbox.backend import (
    RunOutputs,
    RunRequest,
    SandboxBackend,
    SandboxGoneError,
    SandboxId,
)

_LOG = logging.getLogger(__name__)

#: How often it is looked whether the run is to end.
_LOOK_EVERY_S = 0.2
#: How long a stopped sandbox may take to end by itself, with its events, before it is
#: destroyed without them.
_STOP_GRACE_S = 30.0


@contextmanager
def with_packages(backend: SandboxBackend, request: RunRequest) -> Generator[RunRequest]:
    """``request`` with the packages its lockfiles name, for all the sandboxes of one run. They
    are deleted however the block ends."""
    packages = backend.fetch_packages(request)
    if packages is None:
        yield request
        return
    try:
        yield dataclasses.replace(request, packages=packages)
    finally:
        backend.remove_packages(packages)


@contextmanager
def open_sandbox(backend: SandboxBackend, request: RunRequest) -> Generator[SandboxId]:
    """Start a sandbox for ``request`` and destroy it however the block ends. When the request
    is ``stopped`` meanwhile, its task ends, and with it the backend's ``exec`` in the block."""
    sandbox = backend.start(request)
    left = threading.Event()
    watch = threading.Thread(
        target=_end_when_stopped,
        args=(backend, sandbox, request.stopped, left),
        name=f"amp-stop-{sandbox}",
        daemon=True,
    )
    try:
        if request.stopped.is_set():
            raise SandboxGoneError("stopped before the task ran")
        watch.start()
        yield sandbox
    finally:
        left.set()
        if watch.ident is not None:
            watch.join()
        backend.destroy(sandbox)


def _end_when_stopped(
    backend: SandboxBackend, sandbox: SandboxId, stopped: threading.Event, left: threading.Event
) -> None:
    while not stopped.is_set():
        if left.wait(_LOOK_EVERY_S):
            return
    try:
        backend.stop(sandbox)
        if left.wait(_STOP_GRACE_S):
            return
        _LOG.warning("sandbox %s did not end when it was stopped: destroying it", sandbox)
    except Exception as error:
        _LOG.info("destroying sandbox %s, which cannot be stopped: %r", sandbox, error)
    # Until it works, whatever goes wrong: nobody else ends the task before its time is up.
    while not left.is_set():
        try:
            backend.destroy(sandbox)
            return
        except Exception as error:
            _LOG.warning("cannot destroy sandbox %s: %r", sandbox, error)
        left.wait(1)


def execute_run(backend: SandboxBackend, request: RunRequest) -> RunOutputs:
    """Run ``request`` start to finish and return its outputs. The sandbox is gone after."""
    with open_sandbox(backend, request) as sandbox:
        backend.exec(sandbox)
        return backend.collect(sandbox)
