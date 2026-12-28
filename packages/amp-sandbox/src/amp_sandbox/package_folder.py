"""Prepared packages on their way into a box, and what they do there (ADR-0020).

:func:`prepare_folder` makes the folder that agent-microbox copies into the box
(``--packages``): each package's file, taken from the fetched ones only when it has the hash
that the start commit's lockfile names, in the layout its package manager reads, and AMP's
scripts (:data:`_SCRIPTS`), which install them.

:class:`BoxedPackages` is what the backends put around the task or the checks in the box. The
installation runs there first, offline and as the agent's user: it is the first time that code
of a package can run at all. What ends a run because of a package leaves the box as the only
thing in its patch, which is the way everything leaves it (INV-31).
"""

import hashlib
import os
import re
import secrets
import shlex
import stat
import threading
from collections.abc import Mapping, Sequence
from importlib import resources
from pathlib import Path

from amp_sandbox.backend import SandboxGoneError
from amp_sandbox.lockfiles import LockedPackage, shown
from amp_sandbox.package_fetch import MAX_BYTES, PackageError

#: Where agent-microbox puts the folder in the box (its configuration.md, Prepared packages).
BOX_DIR = "/opt/microbox/packages"
#: How long the installation may take in the agent's box.
MAX_INSTALL_SECONDS = 900
#: More than amp-packages.sh writes.
MAX_PROBLEM_BYTES = 16 * 1024
_MAX_REASON = 2000
_PIECE = 1024 * 1024
#: Why a run whose repository names lockfiles has no fetched packages. Whatever is wrong with the
#: config or the lockfiles is said before.
NOT_FETCHED = (
    "the packages of the repository's lockfiles were not fetched. AMP cannot read the lockfiles"
    " of a commit that has files of more than 64 MiB which git stores as differences from each"
    " other"
)

#: The scripts of :mod:`amp_sandbox.box`, by where they are in the folder.
_SCRIPTS: Mapping[str, str] = {
    "amp/amp-packages.sh": "amp-packages.sh",
    "amp/install.sh": "install.sh",
    "amp/missing.sh": "missing.sh",
    "amp/pip_main.py": "pip_main.py",
    "amp/bin/npm": "offline.sh",
    "amp/bin/npx": "offline.sh",
    "amp/bin/cargo": "offline.sh",
    "amp/bin/amp-need-package": "need.sh",
}


def prepare_folder(
    packages: Sequence[LockedPackage],
    lockfiles: Sequence[str],
    fetched: Path,
    folder: Path,
    stopped: threading.Event | None = None,
) -> None:
    """Make the new ``folder`` with ``packages`` from the directory ``fetched``, for the
    projects whose ``lockfiles`` name them. Raises :class:`PackageError` for a file that is not
    there or not the one the lockfile names, and :class:`SandboxGoneError` once ``stopped``."""
    lists: dict[str, list[str]] = {"python": [], "rust": [], "node": []}
    for package in packages:
        if stopped is not None and stopped.is_set():
            raise SandboxGoneError("stopped while the packages were prepared")
        if package.toolchain == "node":
            # npm's cache finds an archive by its hash alone, and checks that itself again.
            digest = package.digest
            place = f"node/cache/_cacache/content-v2/{package.algorithm}"
            place += f"/{digest[:2]}/{digest[2:4]}/{digest[4:]}"
        else:
            place = f"{package.toolchain}/{package.file_name}"
        _copy(package, fetched / package.stored_name, folder / place)
        if package.toolchain == "python":
            pinned = f"{package.name}=={package.version}"
            lists["python"].append(f"{pinned} --hash={package.algorithm}:{package.digest}")
        elif package.toolchain == "rust":
            lists["rust"].append(f"{package.name} {package.version} {package.digest}")
    for lockfile in lockfiles:
        if lockfile.rsplit("/", 1)[-1] == "package-lock.json":
            lists["node"].append(f"./{lockfile.removesuffix('package-lock.json')}")
    for name, lines in lists.items():
        file = {"python": "requirements.txt", "rust": "crates.txt", "node": "projects.txt"}[name]
        if lines:
            (folder / name).mkdir(parents=True, exist_ok=True)
            (folder / name / file).write_text("".join(f"{line}\n" for line in lines))
    scripts = resources.files("amp_sandbox") / "box"
    for place, script in _SCRIPTS.items():
        file = folder / place
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes((scripts / script).read_bytes())
        file.chmod(0o755)


def _copy(package: LockedPackage, source: Path, target: Path) -> None:
    """A copy, because agent-microbox takes no file that has another name too. The fetch's pod
    reads what the internet sends, so what it left can be anything: a link, a device, a pipe."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        fetched = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError as error:
        raise PackageError(f"{package} was not fetched") from error
    except OSError as error:
        raise PackageError(f"the fetched {package} cannot be read: {error.strerror}") from error
    status = os.fstat(fetched)
    if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_BYTES:
        os.close(fetched)
        raise PackageError(f"the fetched {package} is no file, or too large")
    with open(fetched, "rb") as file, target.open("wb") as copy:
        found, left = hashlib.new(package.algorithm), status.st_size
        while left > 0 and (piece := file.read(min(left, _PIECE))):
            found.update(piece)
            copy.write(piece)
            left -= len(piece)
    if found.hexdigest() != package.digest:
        raise PackageError(f"the fetched {package} does not have the hash the lockfile names")


class BoxedPackages:
    """The packages of one box, in ``folder`` there."""

    def __init__(self, folder: str = BOX_DIR) -> None:
        self._folder = folder
        # No repository has it.
        self._directory = f".amp-packages-{secrets.token_hex(8)}"

    @property
    def report(self) -> str:
        """The path of the problem in the box's patch, if there is one."""
        return f"{self._directory}/problem"

    @property
    def source(self) -> str:
        """The start of a shell script that uses the functions of amp-packages.sh."""
        folder = shlex.quote(self._folder)
        return (
            f"AMP_PACKAGES={folder}; AMP_STATE=$HOME/.amp-packages\n"
            f'. "$AMP_PACKAGES/amp/amp-packages.sh"'
        )

    def around(self, task: str) -> str:
        """A shell script that runs the command ``task`` with the packages installed, and ends
        as it does."""
        return (
            f"{self.source}\n"
            f"if amp_before_task {MAX_INSTALL_SECONDS}; then\n{task}\nstatus=$?\nelse status=1; fi"
        )

    @property
    def end(self) -> str:
        """Ends that script; the first thing after it."""
        return f'amp_after_task "$status" {self._directory}'


def is_late(problem: bytes) -> bool:
    """Whether the untrusted ``problem`` of a box says that the installation's time was up."""
    return problem.startswith(b"late\n")


def problem_message(problem: bytes) -> str:
    """What the untrusted ``problem`` of a box says, as the message of the run."""
    if is_late(problem):
        seconds = re.fullmatch(rb"late\n\n\n(\d{1,6})\n", problem)
        had = f"the {int(seconds[1])} seconds" if seconds else "the time"
        return f"the packages could not be installed within {had} for it"
    kind, package, version, reason, *_ = [
        *problem.decode("utf-8", errors="replace").split("\n", 3),
        "", "", "", "",
    ]  # fmt: skip
    named = " ".join(shown(part) for part in (package, version) if part)
    reason = re.sub(r"\s+", " ", "".join(c if c.isprintable() else " " for c in reason)).strip()
    reason = reason[-_MAX_REASON:]
    if kind in ("failed", "broken"):
        what = f"the package {named}" if named else "a package"
        return f"{what} could not be installed offline in the box: {reason}"
    reason = reason.rstrip(".")
    return (
        f"the agent needs the package {named}, which the lockfiles do not name: {reason}."
        " To allow it, add it to the lockfile and start again"
    )
