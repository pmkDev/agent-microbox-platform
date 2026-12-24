"""A workspace on its way into a box: its start commit, as a git bundle.

- :func:`bundle_start_commit` packs one commit without its history, from the objects of a
  repository and nothing else of it: no other commit, ref, reflog, configuration, hook or
  submodule travels, because the bundle is made in an empty repository that only borrows
  those objects.
- :func:`bundle_commit` says which commit a bundle holds, from the bundle's own header,
  without running git on it.
- :func:`workspace_bundle` is what a backend starts from: the bundle the caller handed over,
  or one of the repository the run names.
- :func:`unpack_start_commit` checks a bundle out. A bundle is untrusted: its objects are
  checked by git (no ``..``, ``.git`` or absolute path, no special file, no path twice), a
  commit that would unpack to more than the limits is refused before a file is written, and
  the whole of it has a time limit, because a few bytes can ask git for endless work.

The commit keeps its id although its parents are missing: it is listed in git's file
``shallow``, on both sides.
"""

import contextlib
import errno
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Generator, Iterator
from pathlib import Path

from amp_sandbox.backend import BackendError, RunRequest

#: The one ref of a bundle: the run's base commit.
BASE_REF = "refs/amp/base"
#: What a workspace may unpack to. The box's disk (5 GiB by default) holds it twice, and
#: the run pod's volume (12 GiB) as often again.
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
MAX_FILES = 200_000  # directories included
#: How long unpacking may take. In lite mode the service gives up on a start after 300 s, and
#: the sandbox has to be gone by then.
MAX_UNPACK_SECONDS = 240

#: A bundle's header holds a signature, at most one capability, one ref and an empty line.
_MAX_HEADER_BYTES = 1024
_OBJECT_ID = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
_HEADER = re.compile(
    rf"# v[23] git bundle\n(?:@object-format=sha(?:1|256)\n)?({_OBJECT_ID}) {BASE_REF}\n\nPACK"
)


class GitError(BackendError):
    """git refused; the message is git's own."""


class BundleError(BackendError):
    """The file is not a git bundle of one start commit."""


class WorkspaceTooLargeError(BackendError):
    """The start commit unpacks to more than a box takes."""


def bundle_start_commit(objects: Path, commit: str, bundle: Path) -> None:
    """Write a bundle of ``commit`` alone, from the object directory ``objects``."""
    with tempfile.TemporaryDirectory(prefix="amp-bundle-") as scratch:
        git_dir = Path(scratch) / "start-commit.git"
        _init(git_dir, commit)
        (git_dir / "objects" / "info").mkdir(exist_ok=True)
        (git_dir / "objects" / "info" / "alternates").write_text(f"{objects.absolute()}\n")
        _git(git_dir, "cat-file", "-e", f"{commit}^{{commit}}")
        _git(git_dir, "update-ref", BASE_REF, commit)
        _git(git_dir, "bundle", "create", "--quiet", str(bundle.absolute()), BASE_REF)


def bundle_commit(bundle: Path) -> str:
    """The commit ``bundle`` holds; refused unless it holds one, as :data:`BASE_REF`, and
    needs no other."""
    with bundle.open("rb") as file:
        start = file.read(_MAX_HEADER_BYTES)
    header = _HEADER.match(start.decode("latin-1"))
    if header is None:
        raise BundleError(f"not a git bundle that holds one commit, as {BASE_REF}, and needs none")
    return header.group(1)


def repository_bundle(repository: str, commit: str, bundle: Path) -> None:
    """Write a bundle of ``commit`` alone, from a ``repository`` git can clone."""
    with tempfile.TemporaryDirectory(prefix="amp-workspace-") as scratch:
        mirror = Path(scratch) / "mirror.git"
        cloned = subprocess.run(  # noqa: S603 - fixed git arguments, the repository after "--"
            [
                *("git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never"),
                *("clone", "--quiet", "--bare", "--no-tags", "--", repository, str(mirror)),
            ],
            cwd=scratch,
            env=_environment(Path(scratch)),
            capture_output=True,
            check=False,
        )
        if cloned.returncode != 0:
            raise GitError(f"git clone failed: {cloned.stderr.decode(errors='replace').strip()}")
        bundle_start_commit(mirror / "objects", commit, bundle)


@contextlib.contextmanager
def workspace_bundle(request: RunRequest, max_bytes: int) -> Generator[Path]:
    """The bundle of the run's base commit, at most ``max_bytes`` large; one that is made
    here is gone after the block."""
    with tempfile.TemporaryDirectory(prefix="amp-workspace-") as scratch:
        bundle = request.workspace_bundle
        if bundle is None:
            assert request.workspace_repository is not None  # noqa: S101 - RunRequest's rule
            bundle = Path(scratch) / "workspace.bundle"
            repository_bundle(request.workspace_repository, request.base_commit, bundle)
        size = bundle.stat().st_size
        if size > max_bytes:
            raise WorkspaceTooLargeError(
                f"the workspace is {size} bytes as a bundle; the limit is {max_bytes} bytes"
            )
        yield bundle


def unpack_start_commit(
    bundle: Path,
    commit: str,
    *,
    git_dir: Path,
    work_tree: Path,
    max_bytes: int = MAX_UNPACKED_BYTES,
    max_files: int = MAX_FILES,
    max_seconds: float = MAX_UNPACK_SECONDS,
) -> None:
    """Check ``commit`` out of the untrusted ``bundle`` into the empty ``work_tree``, with
    git's data in the new ``git_dir``."""
    limit = _TimeLimit(max_seconds)
    if bundle_commit(bundle) != commit:
        raise BundleError(f"the bundle does not hold the start commit {commit}")
    _init(git_dir, commit, work_tree)
    _git(
        git_dir,
        *("-c", "fetch.fsckObjects=true"),
        *("fetch", "--quiet", "--no-tags", str(bundle.absolute()), f"{BASE_REF}:{BASE_REF}"),
        work_tree=work_tree,
        limit=limit,
    )
    _check_size(git_dir, commit, max_bytes, max_files, limit)
    _git(git_dir, "checkout", "--quiet", "--detach", commit, work_tree=work_tree, limit=limit)


def remove_directory(directory: Path) -> None:
    """Delete a directory of the hand-over storage, if it is there. Raises OSError."""
    with contextlib.suppress(FileNotFoundError):
        try:
            # An empty one can be the kubelet's, made for a pod whose workspace was already
            # gone: it is root's, so it can be deleted but not looked into.
            directory.rmdir()
        except OSError as error:
            if error.errno != errno.ENOTEMPTY:
                raise
            shutil.rmtree(directory)


def _init(git_dir: Path, commit: str, work_tree: Path | None = None) -> None:
    """A repository without hooks, configuration or content, in which ``commit`` has no
    parents."""
    object_format = "sha256" if len(commit) == 64 else "sha1"
    options = ("--quiet", "--template=", "--initial-branch=amp-base")
    bare = () if work_tree is not None else ("--bare",)
    _git(git_dir, "init", *options, *bare, f"--object-format={object_format}", work_tree=work_tree)
    (git_dir / "shallow").write_text(f"{commit}\n")


class _TimeLimit:
    """``seconds`` from now, for everything that is done under it."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        return max(0.0, self._end - time.monotonic())

    def reached(self) -> WorkspaceTooLargeError:
        return WorkspaceTooLargeError(
            f"the start commit takes more than {self._seconds:g} seconds to unpack"
        )


def _check_size(
    git_dir: Path, commit: str, max_bytes: int, max_files: int, limit: _TimeLimit
) -> None:
    """Refuse a commit whose files are too many or too large, without unpacking one: a small
    bundle can name the same file or directory any number of times. Stops at the first one
    too many. Directories count (``-t``): git walks them all, also those without a file."""
    files = total = 0
    command = ("ls-tree", "-r", "-t", "-z", "--format=%(objectsize)", commit)
    with _reading(git_dir, command, limit) as sizes:
        for size in sizes:
            files += 1
            total += int(size) if size != "-" else 0
            if files > max_files:
                raise WorkspaceTooLargeError(
                    f"the start commit has more than {max_files} files and directories"
                )
            if total > max_bytes:
                raise WorkspaceTooLargeError(
                    f"the start commit unpacks to more than {max_bytes} bytes"
                )


def _command(git_dir: Path, args: tuple[str, ...], work_tree: Path | None) -> list[str]:
    tree = [] if work_tree is None else [f"--work-tree={work_tree.absolute()}"]
    # Only a file can be fetched from: nothing here ever reaches a network or a helper.
    options = ("core.hooksPath=/dev/null", "protocol.allow=never", "protocol.file.allow=always")
    configured = [part for option in options for part in ("-c", option)]
    return ["git", *configured, f"--git-dir={git_dir.absolute()}", *tree, *args]


def _environment(home: Path) -> dict[str, str]:
    """Nothing of the caller's git: no configuration, credential, replacement or lazy fetch."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
    }


def _git(
    git_dir: Path, *args: str, work_tree: Path | None = None, limit: _TimeLimit | None = None
) -> None:
    process = subprocess.Popen(  # noqa: S603 - fixed git arguments
        _command(git_dir, args, work_tree),
        cwd=git_dir.parent if work_tree is None else work_tree,
        env=_environment(git_dir.parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, stderr = process.communicate(timeout=None if limit is None else limit.left())
    except subprocess.TimeoutExpired as late:
        assert limit is not None  # noqa: S101 - nothing else times out
        raise limit.reached() from late
    finally:
        _end(process)
    if process.returncode != 0:
        step = next(arg for arg in args if arg != "-c" and "=" not in arg)
        raise GitError(f"git {step} failed: {stderr.decode(errors='replace').strip()}")


@contextlib.contextmanager
def _reading(git_dir: Path, args: tuple[str, ...], limit: _TimeLimit) -> Generator[Iterator[str]]:
    """The NUL-separated output of a git command, read while it runs."""
    process = subprocess.Popen(  # noqa: S603 - fixed git arguments
        _command(git_dir, args, None),
        cwd=git_dir.parent,
        env=_environment(git_dir.parent),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.stdout is not None  # noqa: S101 - a pipe was asked for
    output = process.stdout
    # Its end ends the reading below.
    timer = threading.Timer(limit.left(), process.kill)
    timer.start()

    def items() -> Iterator[str]:
        rest = b""
        while chunk := output.read(64 * 1024):
            *complete, rest = (rest + chunk).split(b"\0")
            yield from (item.decode("ascii") for item in complete)

    try:
        yield items()
        if process.wait() != 0:
            raise GitError(f"git {args[0]} failed") if limit.left() else limit.reached()
    finally:
        timer.cancel()
        output.close()
        _end(process)


def _end(process: "subprocess.Popen[bytes]") -> None:
    """Stop a git that still runs, with the helpers it started."""
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    if process.stderr is not None:
        process.stderr.close()
