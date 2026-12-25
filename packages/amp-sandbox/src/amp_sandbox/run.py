"""Driving a run through a SandboxBackend, with destroy on every exit path."""

import dataclasses
from collections.abc import Generator
from contextlib import contextmanager

from amp_sandbox.backend import (
    RunOutputs,
    RunRequest,
    SandboxBackend,
    SandboxGoneError,
    SandboxId,
)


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
    """Start a sandbox for ``request`` and destroy it however the block ends."""
    sandbox = backend.start(request)
    try:
        yield sandbox
    finally:
        backend.destroy(sandbox)


def execute_run(backend: SandboxBackend, request: RunRequest) -> RunOutputs:
    """Run ``request`` start to finish and return its outputs. The sandbox is gone after."""
    with open_sandbox(backend, request) as sandbox:
        if request.stopped.is_set():
            # A kill that came while the backend started it did not see this sandbox yet.
            raise SandboxGoneError("killed before the task ran")
        backend.exec(sandbox)
        return backend.collect(sandbox)
