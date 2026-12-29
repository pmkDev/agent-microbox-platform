"""Untrusted lockfiles are read apart from the sandbox service (T1)."""

import json
import resource
import shutil
import sys
import threading
from pathlib import Path

import pytest
from amp_sandbox.backend import BackendError, SandboxGoneError
from amp_sandbox.lockfile_reader import read_apart
from amp_sandbox.lockfiles import (
    MAX_LOCKFILES_BYTES,
    MAX_PACKAGES,
    LockfileError,
    locked_packages,
)

NODE = {"node": "22.24.0"}


def package_lock(count: int, padding: int = 0) -> bytes:
    """A package-lock.json with ``count`` packages, each with ``padding`` more bytes."""
    packages: dict[str, object] = {"": {"name": "own"}}
    for index in range(count):
        packages[f"node_modules/p{index}"] = {
            "version": "1.0.0",
            "resolved": f"https://registry.npmjs.org/p{index}/-/p{index}-1.0.0.tgz",
            "integrity": "sha512-" + "A" * 86 + "==",
            "engines": {"node": "x" * padding},
        }
    return json.dumps({"lockfileVersion": 3, "packages": packages}).encode()


def test_it_answers_what_the_reader_itself_does() -> None:
    lockfiles = {"package-lock.json": package_lock(3), "web/package-lock.json": package_lock(5)}

    packages = read_apart(lockfiles, NODE, threading.Event())

    assert packages == list(locked_packages(lockfiles, NODE))
    assert len(packages) == 5


def test_a_refused_lockfile_is_refused_in_the_same_words() -> None:
    lockfiles = {"package-lock.json": b"{"}
    with pytest.raises(LockfileError) as here:
        locked_packages(lockfiles, NODE)

    with pytest.raises(LockfileError) as apart:
        read_apart(lockfiles, NODE, threading.Event())

    assert str(apart.value) == str(here.value)


def test_the_largest_lockfiles_that_name_real_packages_can_be_read() -> None:
    padding = MAX_LOCKFILES_BYTES // MAX_PACKAGES - 350
    content = package_lock(MAX_PACKAGES, padding)
    assert MAX_LOCKFILES_BYTES * 0.8 < len(content) <= MAX_LOCKFILES_BYTES

    assert len(read_apart({"package-lock.json": content}, NODE, threading.Event())) == MAX_PACKAGES


def test_a_lockfile_made_to_fill_the_memory_ends_its_run_and_not_the_service() -> None:
    empty = b"{}," * ((MAX_LOCKFILES_BYTES - 100) // 3)
    content = b'{"lockfileVersion": 3, "packages": {}, "x": [' + empty + b"{}]}"
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    with pytest.raises(LockfileError, match="more than 256 MiB of memory"):
        read_apart({"package-lock.json": content}, NODE, threading.Event())

    grown_mib = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) / 1024
    assert grown_mib < 100


def test_the_reader_finds_amps_code_where_the_service_does(monkeypatch: pytest.MonkeyPatch) -> None:
    # As in AMP's own box, where the interpreter does not have it installed.
    monkeypatch.setattr(sys, "executable", str(Path(sys.executable).resolve()))

    packages = read_apart({"package-lock.json": package_lock(1)}, NODE, threading.Event())

    assert len(packages) == 1


def test_a_reader_that_fails_for_another_reason_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", shutil.which("false"))

    with pytest.raises(BackendError, match="ended with exit code 1"):
        read_apart({"package-lock.json": package_lock(1)}, NODE, threading.Event())


def test_a_stopped_run_does_not_wait_for_its_lockfiles() -> None:
    stopped = threading.Event()
    stopped.set()

    with pytest.raises(SandboxGoneError):
        read_apart({"package-lock.json": package_lock(MAX_PACKAGES, 1000)}, NODE, stopped)
