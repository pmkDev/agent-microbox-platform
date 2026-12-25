"""The run store for run outputs: in memory (tests) or on a filesystem (in the cluster, a
volume the exporter mounts read-only). Not MinIO: it exists only with monitoring, as
Langfuse's store, and the run store must work without it (spec, Sandbox service).

Keys are relative, ``/``-separated paths such as ``runs/<run id>/patch.diff``. A key
that is empty, absolute, contains ``..``, ``\\`` or an empty segment is refused, so no
implementation can be made to write outside its store.
"""

import fcntl
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Protocol

_LOG = logging.getLogger(__name__)


def check_key(key: str) -> str:
    segments = key.split("/")
    if not key or "\\" in key or any(s in ("", ".", "..") for s in segments):
        raise ValueError(f"invalid object key: {key!r}")
    return key


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> None:
        """Store ``data`` under ``key``, replacing any earlier object."""
        ...

    def get(self, key: str) -> bytes:
        """The object under ``key``. Raises KeyError when there is none."""
        ...

    def append(self, key: str, data: bytes) -> None:
        """Add ``data`` at the end of the object under ``key``, which exists: all of it, or
        nothing if that fails."""
        ...

    def read(self, key: str, start: int, end: int) -> bytes:
        """The bytes from ``start`` up to ``end`` of the object under ``key``."""
        ...


class InMemoryObjectStore:
    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def put(self, key: str, data: bytes) -> None:
        with self._lock:
            self._objects[check_key(key)] = bytes(data)

    def get(self, key: str) -> bytes:
        with self._lock:
            return self._objects[check_key(key)]

    def append(self, key: str, data: bytes) -> None:
        with self._lock:
            self._objects[check_key(key)] += data

    def read(self, key: str, start: int, end: int) -> bytes:
        return self.get(key)[start:end]


class FilesystemObjectStore:
    """Objects as files below ``root``; :meth:`put` is atomic (temporary file, rename)."""

    def __init__(self, root: Path) -> None:
        self._root = root
        root.mkdir(parents=True, exist_ok=True)

    def wait_until_alone(self) -> None:
        """Wait until no other process has this store, and keep it until this one ends,
        however that happens. In the cluster an update, or a pod that is deleted by hand,
        starts the next service while the last one still ends."""
        # Never closed: the lock goes with the process.
        directory = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _LOG.warning("waiting for the service before this one to end")
            fcntl.flock(directory, fcntl.LOCK_EX)

    def put(self, key: str, data: bytes) -> None:
        path = self._root / check_key(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".partial-")
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(data)
            Path(temporary).replace(path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes:
        try:
            return (self._root / check_key(key)).read_bytes()
        except FileNotFoundError:
            raise KeyError(key) from None

    def append(self, key: str, data: bytes) -> None:
        with (self._root / check_key(key)).open("r+b", buffering=0) as file:
            size = file.seek(0, os.SEEK_END)
            try:
                written = 0
                while written < len(data):
                    written += file.write(data[written:])
            except BaseException:
                # A full disk: half an entry would spoil the ones after it.
                file.truncate(size)
                raise

    def read(self, key: str, start: int, end: int) -> bytes:
        with (self._root / check_key(key)).open("rb") as file:
            file.seek(start)
            return file.read(end - start)
