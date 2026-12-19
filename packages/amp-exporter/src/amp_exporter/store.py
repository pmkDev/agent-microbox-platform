"""Where the exporter reads stored runs from.

The sandbox service stores each run's event file and run summary. :class:`RunStore` is the
small interface the exporter needs from that storage; :class:`FilesystemRunStore` reads a
directory, and an object-storage reader can implement the same interface later.

Layout: ``<run_id>.jsonl`` (the event file) and ``<run_id>.summary.json`` (the run summary).
Anything else in the store is ignored.
"""

import errno
import os
import re
import stat
from pathlib import Path
from typing import Protocol

EVENTS_SUFFIX = ".jsonl"
SUMMARY_SUFFIX = ".summary.json"
DEFAULT_MAX_EVENTS_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_SUMMARY_BYTES = 64 * 1024

_RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{16}")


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

    def _read(self, run_id: str, suffix: str, max_bytes: int) -> bytes | None:
        # The id becomes a path: only a run id, never a path of its own.
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError("not a run id")
        name = run_id + suffix
        try:
            fd = os.open(self._directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
            raise FileTooLargeError(name)
        return data
