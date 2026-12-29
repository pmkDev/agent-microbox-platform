"""The hand-over storage: how files get from the sandbox service into its pods in the cluster."""

import shutil
from pathlib import Path
from typing import Protocol

from amp_sandbox.backend import PackagesId, SandboxId
from amp_sandbox.microvm_runner import BUNDLE_NAME, PATCH_NAME, STOP_NAME
from amp_sandbox.package_cache import PackageCache
from amp_sandbox.package_fetch import write_request
from amp_sandbox.workspace import remove_directory

#: Of a fetch's directory: what its pod reads, and what it writes.
LOCKFILES_SUBDIR = "lockfiles"
PACKAGES_SUBDIR = "packages"
#: The package cache. It outlives the runs and the service.
PACKAGE_CACHE_NAME = "package-cache"


class HandoverStorage(Protocol):
    """The storage in the cluster through which a run pod gets its workspace: one directory
    per sandbox, named after it."""

    def place(self, sandbox: SandboxId, bundle: Path, patch: bytes | None) -> None:
        """Put ``bundle`` into the sandbox's new directory, and for a check box the ``patch``
        next to it. Raises OSError."""
        ...

    def place_lockfiles(
        self, packages: PackagesId, lockfiles: dict[str, bytes], toolchains: dict[str, str]
    ) -> None:
        """Make the fetch's directory: what its pod reads in :data:`LOCKFILES_SUBDIR`
        (:func:`amp_sandbox.package_fetch.write_request`), and :data:`PACKAGES_SUBDIR`, empty,
        which the pod can write; and the package cache, if there is none yet. Raises OSError."""
        ...

    def keep_packages(self, packages: PackagesId) -> None:
        """Put what the fetch got into the package cache, for later runs. Its pod must be gone."""
        ...

    def stop(self, sandbox: SandboxId) -> None:
        """Put the empty file :data:`STOP_NAME` into the sandbox's directory. Raises OSError."""
        ...

    def remove(self, name: SandboxId | PackagesId) -> None:
        """Delete a sandbox's or a fetch's directory, if there is one. Raises OSError."""
        ...

    def fetched(self, packages: PackagesId) -> Path:
        """Where this process finds what a fetch's pod has put into its directory."""
        ...

    @property
    def scratch(self) -> Path | None:
        """Where this process has room for a repository's objects; None for the system's place
        for temporary files."""
        ...


class HandoverDirectory:
    """The hand-over storage where this process has it mounted."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._cache = PackageCache(root / PACKAGE_CACHE_NAME)

    def place(self, sandbox: SandboxId, bundle: Path, patch: bytes | None) -> None:
        directory = self._root / sandbox
        # Who may enter is the storage's group (its set-group-id bit), the run pods' UID.
        directory.mkdir(mode=0o750)
        placed = directory / BUNDLE_NAME
        try:
            # No second copy of a repository that was handed over: it is in the same storage.
            placed.hardlink_to(bundle)
        except OSError:
            shutil.copyfile(bundle, placed)
        placed.chmod(0o640)
        if patch is not None:
            (directory / PATCH_NAME).write_bytes(patch)
            (directory / PATCH_NAME).chmod(0o640)

    def place_lockfiles(
        self, packages: PackagesId, lockfiles: dict[str, bytes], toolchains: dict[str, str]
    ) -> None:
        (self._root / PACKAGE_CACHE_NAME).mkdir(mode=0o750, exist_ok=True)
        directory = self._root / packages
        directory.mkdir(mode=0o750)
        (directory / LOCKFILES_SUBDIR).mkdir(mode=0o750)
        write_request(directory / LOCKFILES_SUBDIR, lockfiles, toolchains)
        writable = directory / PACKAGES_SUBDIR
        writable.mkdir(mode=0o750)
        # Whatever the umask is; the group stays the storage's.
        writable.chmod(writable.stat().st_mode | 0o070)

    def keep_packages(self, packages: PackagesId) -> None:
        self._cache.keep(self.fetched(packages))

    def stop(self, sandbox: SandboxId) -> None:
        (self._root / sandbox / STOP_NAME).touch(mode=0o640)

    def remove(self, name: SandboxId | PackagesId) -> None:
        remove_directory(self._root / name)

    def fetched(self, packages: PackagesId) -> Path:
        return self._root / packages / PACKAGES_SUBDIR

    @property
    def scratch(self) -> Path | None:
        return self._root
