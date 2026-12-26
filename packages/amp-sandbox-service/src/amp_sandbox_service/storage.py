"""The run store for run outputs: in memory (tests) or on a filesystem (in the cluster, a
volume the exporter mounts read-only). Not MinIO: it exists only with monitoring, as
Langfuse's store, and the run store must work without it (spec, Sandbox service).

Keys are relative, ``/``-separated paths such as ``runs/<run id>/patch.diff``. A key
that is empty, absolute, contains ``..``, ``\\`` or an empty segment is refused, so no
implementation can be made to write outside its store. What lists or deletes follows no
symbolic link either: a link in the store, or what it points to, is not the store's.
"""

import contextlib
import errno
import fcntl
import io
import logging
import os
import stat
import tempfile
import threading
from collections.abc import Generator
from pathlib import Path
from typing import BinaryIO, Protocol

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
        """The bytes from ``start`` up to ``end`` of the object under ``key``. Raises
        KeyError when there is none."""
        ...

    def open(self, key: str) -> BinaryIO:
        """The object under ``key``, to be read in parts: also once it has been deleted.
        Raises KeyError when there is none."""
        ...

    def folders(self, prefix: str) -> frozenset[str]:
        """The names of the folders directly below ``prefix``."""
        ...

    def objects(self, folder: str) -> frozenset[str]:
        """The names of the objects directly in ``folder``."""
        ...

    def delete(self, key: str) -> None:
        """Delete the object under ``key``, for good. Nothing happens when there is none."""
        ...

    def delete_unfinished(self, folder: str) -> None:
        """Delete what a :meth:`put` directly into ``folder`` left when its process was killed.
        Only for a folder that nobody writes to now."""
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

    def open(self, key: str) -> BinaryIO:
        return io.BytesIO(self.get(key))

    def folders(self, prefix: str) -> frozenset[str]:
        return frozenset(name for name, _, below in self._below(prefix) if below)

    def objects(self, folder: str) -> frozenset[str]:
        return frozenset(name for name, _, below in self._below(folder) if not below)

    def delete(self, key: str) -> None:
        with self._lock:
            self._objects.pop(check_key(key), None)

    def delete_unfinished(self, folder: str) -> None:
        check_key(folder)  # a killed process leaves nothing in memory

    def _below(self, folder: str) -> list[tuple[str, str, str]]:
        start = check_key(folder) + "/"
        with self._lock:
            return [
                key.removeprefix(start).partition("/")
                for key in self._objects
                if key.startswith(start)
            ]


#: How the name of a file begins that :meth:`FilesystemObjectStore.put` has not finished.
_UNFINISHED = ".partial-"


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
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=_UNFINISHED)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(data)
                # Before the rename: whoever finds the object after a power cut finds it whole.
                file.flush()
                os.fsync(file.fileno())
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
        with self.open(key) as file:
            file.seek(start)
            return file.read(end - start)

    def open(self, key: str) -> BinaryIO:
        try:
            return (self._root / check_key(key)).open("rb")
        except FileNotFoundError:
            raise KeyError(key) from None

    def folders(self, prefix: str) -> frozenset[str]:
        with self._folder(check_key(prefix)) as folder:
            if folder is None:
                return frozenset()
            with os.scandir(folder) as entries:
                return frozenset(e.name for e in entries if e.is_dir(follow_symlinks=False))

    def objects(self, folder: str) -> frozenset[str]:
        with self._folder(check_key(folder)) as opened:
            if opened is None:
                return frozenset()
            with os.scandir(opened) as entries:
                return frozenset(e.name for e in entries if e.is_file(follow_symlinks=False))

    def delete(self, key: str) -> None:
        folder, _, name = check_key(key).rpartition("/")
        with self._folder(folder) as opened:
            if opened is None:
                return
            with contextlib.suppress(FileNotFoundError):
                if stat.S_ISREG(os.stat(name, dir_fd=opened, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=opened)

    def delete_unfinished(self, folder: str) -> None:
        for name in self.objects(folder):
            if name.startswith(_UNFINISHED):
                self.delete(f"{folder}/{name}")

    @contextlib.contextmanager
    def _folder(self, name: str) -> Generator[int | None]:
        """The folder ``name`` (empty: the store's root), opened; None when there is none, or
        a link on the way."""
        flags = os.O_RDONLY | os.O_DIRECTORY
        opened = os.open(self._root, flags)
        try:
            for segment in name.split("/") if name else ():
                try:
                    inner = os.open(segment, flags | os.O_NOFOLLOW, dir_fd=opened)
                except OSError as error:
                    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        yield None
                        return
                    raise
                os.close(opened)
                opened = inner
            yield opened
        finally:
            os.close(opened)
