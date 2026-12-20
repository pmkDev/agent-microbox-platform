"""Where the exporter reads stored runs from.

The sandbox service stores each run's event file, run summary and AMP's run metadata (the
scenario). :class:`RunStore` is the small interface the exporter needs from that storage.
Two layouts implement it, both directories (the sandbox service's run store is a volume,
not object storage):

- :class:`FilesystemRunStore`, one flat directory: ``<run_id>.jsonl`` (the event file),
  ``<run_id>.summary.json`` (the run summary) and ``<run_id>.run.json`` (the metadata).
- :class:`SandboxServiceRunStore`, the sandbox service's store directory:
  ``runs/<run_id>/events.jsonl``, ``summary.json`` and ``run.json``.

Anything else in the store is ignored, and symbolic links are never followed.
"""

import errno
import os
import stat
from pathlib import Path
from typing import Protocol

from amp_common.ids import RUN_ID

EVENTS_SUFFIX = ".jsonl"
SUMMARY_SUFFIX = ".summary.json"
METADATA_SUFFIX = ".run.json"
DEFAULT_MAX_EVENTS_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_SUMMARY_BYTES = 64 * 1024

_RUN_ID = RUN_ID


class FileTooLargeError(Exception):
    """A stored file is larger than the store reads."""


class RunStore(Protocol):
    """Read access to stored runs."""

    def run_ids(self) -> list[str]:
        """Ids of the runs with an event file or a run summary, in any order."""
        ...

    def read_events(self, run_id: str) -> bytes | None:
        """The run's event file, or None if there is none. Raises FileTooLargeError or OSError."""
        ...

    def read_summary(self, run_id: str) -> bytes | None:
        """The run's summary, or None if there is none. Raises FileTooLargeError or OSError."""
        ...

    def read_metadata(self, run_id: str) -> bytes | None:
        """AMP's metadata of the run, or None. Raises FileTooLargeError or OSError."""
        ...


class FilesystemRunStore:
    """A :class:`RunStore` over one directory. Symbolic links are never followed."""

    def __init__(
        self,
        directory: Path,
        *,
        max_events_bytes: int = DEFAULT_MAX_EVENTS_BYTES,
        max_summary_bytes: int = DEFAULT_MAX_SUMMARY_BYTES,
    ) -> None:
        self._directory = directory
        self._max_events_bytes = max_events_bytes
        self._max_summary_bytes = max_summary_bytes

    def run_ids(self) -> list[str]:
        ids: set[str] = set()
        with os.scandir(self._directory) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                for suffix in (EVENTS_SUFFIX, SUMMARY_SUFFIX):
                    stem = entry.name.removesuffix(suffix)
                    if stem != entry.name and _RUN_ID.fullmatch(stem):
                        ids.add(stem)
        return sorted(ids)

    def read_events(self, run_id: str) -> bytes | None:
        return self._read(run_id, EVENTS_SUFFIX, self._max_events_bytes)

    def read_summary(self, run_id: str) -> bytes | None:
        return self._read(run_id, SUMMARY_SUFFIX, self._max_summary_bytes)

    def read_metadata(self, run_id: str) -> bytes | None:
        return self._read(run_id, METADATA_SUFFIX, self._max_summary_bytes)

    def _read(self, run_id: str, suffix: str, max_bytes: int) -> bytes | None:
        # The id becomes a path: only a run id, never a path of its own.
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError("not a run id")
        return _read_regular_file(self._directory / (run_id + suffix), max_bytes)


class SandboxServiceRunStore:
    """A :class:`RunStore` over the sandbox service's store directory (``runs/<run_id>/``)."""

    def __init__(
        self,
        directory: Path,
        *,
        max_events_bytes: int = DEFAULT_MAX_EVENTS_BYTES,
        max_summary_bytes: int = DEFAULT_MAX_SUMMARY_BYTES,
    ) -> None:
        self._runs = directory / "runs"
        self._max_events_bytes = max_events_bytes
        self._max_summary_bytes = max_summary_bytes

    def run_ids(self) -> list[str]:
        try:
            entries = os.scandir(self._runs)
        except FileNotFoundError:
            # The sandbox service creates runs/ with its first run.
            return []
        with entries:
            return sorted(
                entry.name
                for entry in entries
                if entry.is_dir(follow_symlinks=False) and _RUN_ID.fullmatch(entry.name)
            )

    def read_events(self, run_id: str) -> bytes | None:
        return self._read(run_id, "events.jsonl", self._max_events_bytes)

    def read_summary(self, run_id: str) -> bytes | None:
        return self._read(run_id, "summary.json", self._max_summary_bytes)

    def read_metadata(self, run_id: str) -> bytes | None:
        return self._read(run_id, "run.json", self._max_summary_bytes)

    def _read(self, run_id: str, name: str, max_bytes: int) -> bytes | None:
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError("not a run id")
        try:
            directory = os.open(self._runs / run_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as error:
            # A symbolic link (ELOOP) or not a directory: no stored run.
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                return None
            raise
        try:
            return _read_regular_file(name, max_bytes, directory=directory)
        finally:
            os.close(directory)


def _read_regular_file(
    path: Path | str, max_bytes: int, *, directory: int | None = None
) -> bytes | None:
    """A regular file's content, never through a symbolic link; None when there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    except OSError as error:
        # O_NOFOLLOW on a symbolic link: not a stored file.
        if error.errno == errno.ELOOP:
            return None
        raise
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return None
        data = file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FileTooLargeError(Path(path).name)
    return data
