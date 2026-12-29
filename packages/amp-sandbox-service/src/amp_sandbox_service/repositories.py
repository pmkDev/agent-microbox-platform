"""Repositories handed over to the service, each waiting for the one run that uses it.

A caller announces a repository's size, uploads it, and names it in one run request
(``docs/run-interface.md``, Handing over a repository). It arrives as a git bundle of the
run's start commit and is untrusted: here only its bytes are counted, as they come, and its
header is read (:func:`amp_sandbox.workspace.bundle_commit`). git reads it first where the
box is made.

Each lies in a directory of its own in the hand-over storage, which nothing but this
service writes. It goes

- with its run, however that ends (:meth:`Repositories.remove`),
- when no run has asked for it in time (:meth:`Repositories.expire`),
- and whatever a service that died left there, when the next one starts
  (:meth:`Repositories.clear`).
"""

import asyncio
import logging
import os
import secrets
import threading
import time
from collections.abc import AsyncIterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from amp_sandbox.handover import PACKAGE_CACHE_NAME
from amp_sandbox.workspace import BundleError, bundle_commit, remove_directory
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from amp_sandbox_service.interface import ErrorCode, RefusedError

_LOG = logging.getLogger(__name__)
_BUNDLE = "workspace.bundle"
_MIB = 1024 * 1024
#: How long a repository waits for the run that uses it, from its announcement.
REPOSITORY_TTL_S = 15 * 60.0


@dataclass
class _Waiting:
    """An announced repository; one that has arrived has a commit."""

    size: int
    #: When it expires, by the monotonic clock.
    until: float
    uploading: bool = False
    commit: str | None = None


def _unknown(repository_id: str) -> RefusedError:
    return RefusedError(
        ErrorCode.UNKNOWN_REPOSITORY,
        f"no handed-over repository {repository_id!r} is waiting: each is uploaded once,"
        " used by one run, and gone when no run asks for it in time",
    )


class Repositories:
    """The repositories in ``directory``, the hand-over storage, each for ``ttl_s`` until a
    run claims it. The backends keep runs' packages in the same directory, and the microVM backend
    its sandboxes' workspaces (:class:`amp_sandbox.handover.HandoverDirectory`); :meth:`clear`
    deletes those too, so it is only for the service's start and end."""

    def __init__(self, directory: Path, max_bytes: int, ttl_s: float = REPOSITORY_TTL_S) -> None:
        self._directory = directory
        self._max_bytes = max_bytes
        self._ttl_s = ttl_s
        self._waiting: dict[str, _Waiting] = {}
        self._lock = threading.Lock()

    def announce(self, size: int) -> str:
        """The id under which a repository of ``size`` bytes may be uploaded."""
        if size > self._max_bytes:
            raise RefusedError(
                ErrorCode.REPOSITORY_TOO_LARGE,
                f"the repository is {size / _MIB:.1f} MiB ({size} bytes) as a git bundle of its"
                f" start commit; this platform takes at most {self._max_bytes / _MIB:.1f} MiB",
            )
        repository_id = f"repo-{secrets.token_hex(16)}"
        with self._lock:
            self._waiting[repository_id] = _Waiting(size, time.monotonic() + self._ttl_s)
        return repository_id

    async def receive(self, repository_id: str, chunks: AsyncIterable[bytes]) -> str:
        """Store the upload of an announced repository; the commit it holds. One that is
        refused is not kept, and its id is spent."""
        with self._lock:
            waiting = self._waiting.get(repository_id)
            if waiting is None or waiting.uploading:
                raise _unknown(repository_id)
            waiting.uploading = True
        try:
            file = await run_in_threadpool(self._create, repository_id)
            try:
                received = 0
                # Also when the caller goes silent: an open file keeps its disk space.
                async with asyncio.timeout(waiting.until - time.monotonic()):
                    async for chunk in chunks:
                        received += len(chunk)
                        if received > waiting.size:
                            raise RefusedError(
                                ErrorCode.REPOSITORY_TOO_LARGE,
                                f"the upload is larger than the {waiting.size} bytes announced",
                            )
                        await run_in_threadpool(file.write, chunk)
            finally:
                await run_in_threadpool(file.close)
            if received < waiting.size:
                raise RefusedError(
                    ErrorCode.INVALID_REPOSITORY,
                    f"the upload ended after {received} of the {waiting.size} bytes announced",
                )
            if not self._holds(repository_id):  # it expired while it arrived
                raise _unknown(repository_id)
            commit = await run_in_threadpool(bundle_commit, self._path(repository_id))
        except BaseException as error:
            with self._lock:
                self._waiting.pop(repository_id, None)
            await run_in_threadpool(self.remove, repository_id)
            if isinstance(error, BundleError):
                raise RefusedError(ErrorCode.INVALID_REPOSITORY, str(error)) from error
            if isinstance(error, TimeoutError):
                raise _unknown(repository_id) from error
            if isinstance(error, ClientDisconnect):
                raise RefusedError(ErrorCode.INVALID_REPOSITORY, "the upload broke off") from error
            raise
        waiting.commit = commit
        return commit

    def find(self, repository_id: str, commit: str) -> Path:
        """The bundle of a repository that waits for a run on ``commit``."""
        with self._lock:
            waiting = self._waiting.get(repository_id)
        if waiting is None or waiting.commit is None:
            raise _unknown(repository_id)
        if waiting.commit != commit:
            raise RefusedError(
                ErrorCode.INVALID_REQUEST,
                f"base_commit must be the commit that was handed over, {waiting.commit}",
            )
        return self._path(repository_id)

    def hold(self, path: Path) -> bool:
        """Whether ``path``, one without links, is in the hand-over storage."""
        return path.is_relative_to(self._directory.resolve())

    def claim(self, repository_id: str) -> None:
        """Take the repository for one run: from here on no other run can name it, it no
        longer expires, and the caller removes it."""
        with self._lock:
            if self._waiting.pop(repository_id, None) is None:
                raise _unknown(repository_id)

    def expire(self, repository_id: str) -> None:
        """Remove the repository unless a run has claimed it."""
        with self._lock:
            unclaimed = self._waiting.pop(repository_id, None)
        if unclaimed is not None:
            self.remove(repository_id)

    def remove(self, repository_id: str) -> None:
        """Delete the repository, if it is still here."""
        self._delete(self._directory / repository_id)

    def clear(self) -> None:
        """Empty the hand-over storage, but for the package cache, which is for later runs."""
        with self._lock:
            self._waiting.clear()
        for left in self._directory.iterdir():
            if left.name != PACKAGE_CACHE_NAME:
                self._delete(left)

    def _delete(self, directory: Path) -> None:
        try:
            remove_directory(directory)
        except OSError:
            # The next start of the service tries again.
            _LOG.exception("cannot delete %s from the hand-over storage", directory.name)

    def _holds(self, repository_id: str) -> bool:
        with self._lock:
            return repository_id in self._waiting

    def _path(self, repository_id: str) -> Path:
        return self._directory / repository_id / _BUNDLE

    def _create(self, repository_id: str) -> BinaryIO:
        path = self._path(repository_id)
        path.parent.mkdir(mode=0o750)
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640), "wb")
