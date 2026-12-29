"""The package cache: packages of earlier runs, so that a fetch need not download them again
(ADR-0020, amendment of 2026-12-28).

A directory of the hand-over storage with one file for each package, named by its hash. Only the
sandbox service writes to it (:class:`PackageCache`). The pod of a package fetch reads it
(:func:`amp_sandbox.package_fetch.fetch_packages`) and compares each file with the lockfile's
hash, and the runner, or in lite mode the service, does that once more. No run pod and no box
sees it.
"""

import contextlib
import hashlib
import itertools
import logging
import os
import re
import secrets
import shutil
import stat
import threading
from pathlib import Path

from amp_sandbox.lockfiles import MAX_PACKAGES
from amp_sandbox.package_fetch import MAX_BYTES

_LOG = logging.getLogger(__name__)

#: How large the cache may become. The packages that no run used for the longest time go first.
MAX_CACHE_BYTES = 5 * 1024 * 1024 * 1024
#: And how many packages it may have: five times what one run may.
MAX_ENTRIES = 5 * MAX_PACKAGES
_HEX_DIGITS = {"sha256": 64, "sha384": 96, "sha512": 128}
_NAME = re.compile("|".join(f"{name}-[0-9a-f]{{{n}}}" for name, n in _HEX_DIGITS.items()))


class PackageCache:
    """The cache in ``directory``. Its files are the caller's own copies: whoever wrote the
    originals cannot change them afterwards."""

    def __init__(self, directory: Path, max_bytes: int = MAX_CACHE_BYTES) -> None:
        self._directory = directory
        self._max_bytes = max_bytes
        self._lock = threading.Lock()

    def keep(self, fetched: Path) -> None:
        """Take over the packages in ``fetched``, and mark those that are here already as used.
        A file whose content does not have the hash in its name is left out, and so is one that
        does not fit. Never raises OSError: without the cache a run only takes longer.

        A fetch that was taken over can leave anything there, and other runs wait meanwhile. So
        this looks at no more files, and reads no more bytes, than an honest fetch leaves."""
        try:
            with os.scandir(fetched) as found:
                names = sorted(file.name for file in itertools.islice(found, MAX_PACKAGES))
            left = MAX_BYTES
            with self._lock:
                self._directory.mkdir(mode=0o750, exist_ok=True)
                self._remove_partial_files()
                entries = self._entries()
                for name in filter(_NAME.fullmatch, names):
                    try:
                        size = (fetched / name).lstat().st_size
                        if size > left:
                            continue
                        left -= size  # also when it is not kept: it is read either way
                        self._keep(fetched / name, entries)
                    except OSError as error:
                        _LOG.warning("the package cache did not take %s: %s", name, error)
        except OSError as error:
            _LOG.warning("the package cache cannot be used: %s", error)

    def _entries(self) -> dict[str, int]:
        """The size of each entry, the one that no run used for the longest time first."""
        found = [(path.lstat(), path.name) for path in self._directory.iterdir()]
        found.sort(key=lambda entry: entry[0].st_mtime_ns)
        return {name: stats.st_size for stats, name in found}

    def _keep(self, source: Path, entries: dict[str, int]) -> None:
        name, entry = source.name, self._directory / source.name
        # With an opener, so that the descriptor is closed too when this is a directory.
        with open(source, "rb", opener=_open_what_a_fetch_left) as file:
            found = os.fstat(file.fileno())
            size = found.st_size
            if not stat.S_ISREG(found.st_mode) or size > self._max_bytes:
                return
            if entries.get(name) == size and _has_the_hash_of_its_name(entry, name):
                os.utime(entry)
                entries[name] = entries.pop(name)
                return
            # Before anything makes room for it.
            if not _has_the_hash_of_its_name(source, name):
                return
            entry.unlink(missing_ok=True)
            entries.pop(name, None)
            self._make_room(size, entries)
            partial = self._directory / f"partial-{secrets.token_hex(8)}"
            try:
                with partial.open("xb") as copy:
                    shutil.copyfileobj(file, copy)
                if _has_the_hash_of_its_name(partial, name):
                    partial.chmod(0o640)
                    partial.rename(entry)
                    entries[name] = size
            finally:
                partial.unlink(missing_ok=True)

    def _make_room(self, size: int, entries: dict[str, int]) -> None:
        total = size + sum(entries.values())
        while entries and (total > self._max_bytes or len(entries) >= MAX_ENTRIES):
            oldest = next(iter(entries))
            # A fetch that reads it meanwhile keeps its open file, or downloads the package.
            (self._directory / oldest).unlink(missing_ok=True)
            total -= entries.pop(oldest)

    def _remove_partial_files(self) -> None:
        """What a service that was killed did not finish."""
        for path in self._directory.glob("partial-*"):
            path.unlink(missing_ok=True)


def _open_what_a_fetch_left(path: str, flags: int) -> int:
    """No link is followed, and no FIFO waits."""
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _has_the_hash_of_its_name(path: Path, name: str) -> bool:
    algorithm, digest = name.split("-")
    with contextlib.suppress(FileNotFoundError), path.open("rb") as file:
        return hashlib.file_digest(file, algorithm).hexdigest() == digest
    return False
