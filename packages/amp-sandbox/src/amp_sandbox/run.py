"""Driving a run through a SandboxBackend, with destroy on every exit path."""

from collections.abc import Generator
from contextlib import contextmanager

from amp_sandbox.backend import RunOutputs, RunRequest, SandboxBackend, SandboxId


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
        backend.exec(sandbox)
        return backend.collect(sandbox)
