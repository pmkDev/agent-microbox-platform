"""A workspace on its way into a box: its start commit, as a git bundle.

- :func:`bundle_start_commit` packs one commit without its history, from the objects of a
  repository and nothing else of it: no other commit, ref, reflog, configuration, hook or
  submodule travels, because the bundle is made in an empty repository that only borrows
  those objects.
- :func:`bundle_commit` says which commit a bundle holds, from the bundle's own header,
  without running git on it.
- :func:`workspace_bundle` is what a backend starts from: the bundle the caller handed over,
  or one of the repository the run names. Fetching that one has a time limit too, and never
  reads a bundle: a repository on this machine is a directory.
- :func:`read_start_file` reads one file of the start commit, for the platform itself.
- :func:`unpack_start_commit` checks a bundle out. A bundle is untrusted: its objects are
  checked by git (no ``..``, ``.git`` or absolute path, no special file, no path twice), a
  commit that would unpack to more than the limits is refused before a file is written, and
  the whole of it has a time limit, because a few bytes can ask git for endless work.

The commit keeps its id although its parents are missing: it is listed in git's file
``shallow``, on both sides.
"""

import contextlib
import errno
import math
import os
import re
import secrets
import select
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Generator, Iterator, Mapping
from pathlib import Path
from types import MappingProxyType

from amp_sandbox.backend import BackendError, RunRequest, SandboxGoneError

#: The one ref of a bundle: the run's base commit.
BASE_REF = "refs/amp/base"
#: What a workspace may unpack to. The box's disk (5 GiB by default) holds it twice, and
#: the run pod's volume (26 GiB) as often again.
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
MAX_FILES = 200_000  # directories included
#: How long unpacking may take. In lite mode the service gives up on a start after 300 s, and
#: the sandbox has to be gone by then.
MAX_UNPACK_SECONDS = 240
#: How long fetching a run's ``workspace_repository`` and packing its start commit may take.
MAX_FETCH_SECONDS = 240
#: How long reading one file of the start commit may take.
MAX_READ_SECONDS = 30
#: Linux opens no longer path (PATH_MAX), and the work on a path grows faster than its length.
_MAX_PATH_BYTES = 4096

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
    """The start commit is more, or more work, than a run may ask for."""


class TooMuchMemoryError(BackendError):
    """git would need more memory for the start commit than it may have here."""


class StartFileError(BackendError):
    """A file of the start commit that the platform reads is not one it may read."""


class StartFileTooLargeError(StartFileError):
    """It has more bytes than asked for."""


class _Limit:
    """What ends the work done under it: ``seconds`` from now, or ``stopped``."""

    def __init__(
        self, seconds: float, late: str = "", stopped: threading.Event | None = None
    ) -> None:
        self._end = time.monotonic() + seconds
        self._late = f"{late} takes more than {seconds:g} seconds"
        self._stopped = stopped or threading.Event()

    def check(self) -> None:
        """Raises once the work has to end; to be asked every :data:`_POLL_S`."""
        if self._stopped.is_set():
            raise SandboxGoneError("stopped while the workspace was prepared")
        if time.monotonic() >= self._end:
            raise WorkspaceTooLargeError(self._late)


#: What git may ask for in one piece where the sandbox service itself runs it. It has to hold a
#: file as a whole when that is stored as a difference from another one.
_MAX_ALLOCATION_MIB = 64
_POLL_S = 0.1
_UNLIMITED = _Limit(math.inf)


def bundle_start_commit(
    objects: Path, commit: str, bundle: Path, limit: _Limit = _UNLIMITED
) -> None:
    """Write a bundle of ``commit`` alone, from the object directory ``objects``."""
    with tempfile.TemporaryDirectory(prefix="amp-bundle-") as scratch:
        git_dir = Path(scratch) / "start-commit.git"
        _init(git_dir, commit, limit)
        (git_dir / "objects" / "info").mkdir(exist_ok=True)
        (git_dir / "objects" / "info" / "alternates").write_text(f"{objects.absolute()}\n")
        _git(git_dir, "cat-file", "-e", f"{commit}^{{commit}}", limit=limit)
        _git(git_dir, "update-ref", BASE_REF, commit, limit=limit)
        create = ("bundle", "create", "--quiet", str(bundle.absolute()), BASE_REF)
        _git(git_dir, *create, limit=limit)


def bundle_commit(bundle: Path) -> str:
    """The commit ``bundle`` holds; refused unless it holds one, as :data:`BASE_REF`, and
    needs no other."""
    with bundle.open("rb") as file:
        start = file.read(_MAX_HEADER_BYTES)
    header = _HEADER.match(start.decode("latin-1"))
    if header is None:
        raise BundleError(f"not a git bundle that holds one commit, as {BASE_REF}, and needs none")
    return header.group(1)


def local_repository(repository: str) -> Path | None:
    """Where on this machine ``repository`` is, without links and detours; None when it is
    on another one. Raises ValueError for a relative path and for one that is too long."""
    scheme, separator, rest = repository.partition("://")
    if separator and scheme == "file":
        path = urllib.parse.unquote(rest)
    elif separator or ":" in repository.split("/", 1)[0]:  # a URL, or git's host:path
        return None
    else:
        path = repository
    if not path.startswith("/"):
        raise ValueError("a workspace_repository on the service's machine needs an absolute path")
    if len(os.fsencode(path)) > _MAX_PATH_BYTES:
        raise ValueError(f"the path of a workspace_repository is at most {_MAX_PATH_BYTES} bytes")
    return Path(path).resolve()


def _repository_bundle(repository: str, commit: str, bundle: Path, limit: _Limit) -> None:
    """Write a bundle of ``commit`` alone, from a ``repository`` git can clone."""
    local = local_repository(repository)
    if local is None:
        # git reads nothing of this machine, however it understands the address.
        allowed, source = ("http", "https", "git", "ssh"), repository
    else:
        # As a URL, git takes only a directory for a repository, never a bundle.
        allowed, source = ("file",), local.as_uri()
    options = ["core.hooksPath=/dev/null", "protocol.allow=never"]
    options += [f"protocol.{protocol}.allow=always" for protocol in allowed]
    configured = [part for option in options for part in ("-c", option)]
    with tempfile.TemporaryDirectory(prefix="amp-workspace-") as scratch:
        mirror = Path(scratch) / "mirror.git"
        clone = ("clone", "--quiet", "--bare", "--no-tags", "--", source, str(mirror))
        _run(["git", *configured, *clone], "clone", Path(scratch), Path(scratch), limit)
        bundle_start_commit(mirror / "objects", commit, bundle, limit)


@contextlib.contextmanager
def workspace_bundle(
    request: RunRequest, max_bytes: int, max_seconds: float = MAX_FETCH_SECONDS
) -> Generator[Path]:
    """The bundle of the run's base commit, at most ``max_bytes`` large; one that is made
    here takes at most ``max_seconds``, ends when the run is stopped, and is gone after the
    block."""
    with tempfile.TemporaryDirectory(prefix="amp-workspace-") as scratch:
        bundle = request.workspace_bundle
        if bundle is None:
            assert request.workspace_repository is not None  # noqa: S101 - RunRequest's rule
            bundle = Path(scratch) / "workspace.bundle"
            limit = _Limit(max_seconds, "fetching the workspace repository", request.stopped)
            _repository_bundle(request.workspace_repository, request.base_commit, bundle, limit)
        size = bundle.stat().st_size
        if size > max_bytes:
            raise WorkspaceTooLargeError(
                f"the workspace is {size} bytes as a bundle; the limit is {max_bytes} bytes"
            )
        yield bundle


@contextlib.contextmanager
def start_commit_objects(
    bundle: Path, commit: str, *, parent: Path | None = None, stopped: threading.Event | None = None
) -> Generator[Path]:
    """git's data of ``commit`` from the untrusted ``bundle``, to read single files of it with
    :func:`read_start_file`; no file is unpacked. In a new directory in ``parent``, gone after
    the block. Raises :class:`TooMuchMemoryError` for a commit with large files that git stores as
    differences: this runs in the sandbox service, whose memory all runs share, and
    :func:`unpack_start_commit` in a sandbox takes them."""
    limit = _Limit(MAX_UNPACK_SECONDS, "reading the start commit", stopped)
    with tempfile.TemporaryDirectory(prefix="amp-start-commit-", dir=parent) as scratch:
        git_dir = Path(scratch) / "objects.git"
        _take_in(bundle, commit, git_dir, None, limit, max_allocation_mib=_MAX_ALLOCATION_MIB)
        yield git_dir


def unpack_start_commit(
    bundle: Path,
    commit: str,
    *,
    git_dir: Path,
    work_tree: Path,
    max_bytes: int = MAX_UNPACKED_BYTES,
    max_files: int = MAX_FILES,
    max_seconds: float = MAX_UNPACK_SECONDS,
    stopped: threading.Event | None = None,
) -> None:
    """Check ``commit`` out of the untrusted ``bundle`` into the empty ``work_tree``, with
    git's data in the new ``git_dir``. Ends when ``stopped`` is set."""
    limit = _Limit(max_seconds, "unpacking the start commit", stopped)
    _take_in(bundle, commit, git_dir, work_tree, limit)
    _check_size(git_dir, commit, max_bytes, max_files, limit)
    _git(git_dir, "checkout", "--quiet", "--detach", commit, work_tree=work_tree, limit=limit)


def _take_in(
    bundle: Path,
    commit: str,
    git_dir: Path,
    work_tree: Path | None,
    limit: _Limit,
    max_allocation_mib: int = 0,
) -> None:
    """Make the new repository ``git_dir`` with the objects of ``bundle``, checked by git, which
    asks for at most ``max_allocation_mib`` of memory in one piece, if that is not 0."""
    if bundle_commit(bundle) != commit:
        raise BundleError(f"the bundle does not hold the start commit {commit}")
    _init(git_dir, commit, limit, work_tree)
    try:
        _git(
            git_dir,
            # One thread, and large files not in memory: this also runs in the sandbox service.
            *("-c", "fetch.fsckObjects=true", "-c", "pack.threads=1"),
            *("-c", "core.bigFileThreshold=16m"),
            *("fetch", "--quiet", "--no-tags", str(bundle.absolute()), f"{BASE_REF}:{BASE_REF}"),
            work_tree=work_tree,
            limit=limit,
            environment={"GIT_ALLOC_LIMIT": f"{max_allocation_mib}m"} if max_allocation_mib else {},
        )
    except GitError as error:
        if max_allocation_mib and "attempting to allocate" in str(error):
            raise TooMuchMemoryError(str(error)) from error
        raise


def head_commit(git_dir: Path) -> str:
    """The commit that is checked out in ``git_dir``."""
    limit = _Limit(MAX_READ_SECONDS, "reading the checked-out commit", None)
    return _output(git_dir, "rev-parse", "--verify", "HEAD", limit=limit).decode().strip()


def read_start_file(
    git_dir: Path,
    commit: str,
    name: str,
    *,
    max_bytes: int,
    max_seconds: float = MAX_READ_SECONDS,
    stopped: threading.Event | None = None,
) -> bytes | None:
    """The file ``name``, a path from the root of ``commit``, from git's objects and never from a
    working tree; None when the commit has none. Raises :class:`StartFileError` for a link, a
    directory or a submodule, and for a file of more than ``max_bytes``."""
    limit = _Limit(max_seconds, f"reading {name} of the start commit", stopped)
    entry = "--format=%(objectmode) %(objectsize) %(objectname)"
    # Reading the commit first: ls-tree says nothing of a path that is not there.
    listed = _output(
        git_dir, "ls-tree", "--full-tree", "-z", entry, commit, "--", name, limit=limit
    )
    if not listed:
        return None
    mode, size, blob = listed.decode("ascii").rstrip("\0").split(" ")
    if mode not in ("100644", "100755"):
        raise StartFileError(f"{name} must be a regular file, not a link or a directory")
    if int(size) > max_bytes:
        raise StartFileTooLargeError(
            f"{name} is {size} bytes, larger than the limit of {max_bytes}"
        )
    return _output(git_dir, "cat-file", "blob", blob, limit=limit)


def commit_with_files(
    git_dir: Path, work_tree: Path, commit: str, files: Mapping[str, bytes]
) -> str:
    """Commit ``commit`` with each of ``files``, paths from its root, set to its content, in the
    checkout that :func:`unpack_start_commit` made of it, and check it out. Returns the new
    commit, which has no parent and exists in this repository only."""
    limit = _Limit(MAX_UNPACK_SECONDS, "committing AMP's files")
    for name, content in files.items():
        (git_dir / "amp-file").write_bytes(content)
        file = str((git_dir / "amp-file").absolute())
        blob = _output(git_dir, "hash-object", "-w", "--no-filters", file, limit=limit)
        entry = f"100644,{blob.decode('ascii').strip()},{name}"
        add = ("update-index", "--add", "--cacheinfo", entry)
        _git(git_dir, *add, work_tree=work_tree, limit=limit)
    return _commit_index(git_dir, work_tree, f"{commit} with AMP's {', '.join(files)}", limit)


def commit_with_patch(git_dir: Path, work_tree: Path, commit: str, patch: Path) -> str:
    """:func:`commit_with_files`, with an untrusted ``patch`` against ``commit`` instead. What
    it makes of the commit has the limits of a start commit."""
    limit = _Limit(MAX_UNPACK_SECONDS, "applying the patch")
    try:
        _git(git_dir, *_APPLY, str(patch.absolute()), work_tree=work_tree, limit=limit)
    except GitError as error:
        raise GitError(f"the patch does not apply: {error}") from None
    tree = _output(git_dir, "write-tree", limit=limit).decode("ascii").strip()
    _check_size(git_dir, tree, MAX_UNPACKED_BYTES, MAX_FILES, limit)
    return _commit_index(git_dir, work_tree, f"{commit} with the agent's patch", limit)


#: Applies a patch to the index alone, byte for byte. git refuses a path that leads out of the
#: repository or into its data.
_APPLY = ("apply", "--cached", "--whitespace=nowarn")


def _commit_index(git_dir: Path, work_tree: Path, message: str, limit: _Limit) -> str:
    tree = _output(git_dir, "write-tree", limit=limit).decode("ascii").strip()
    identity = ("-c", "user.name=AMP", "-c", "user.email=amp@invalid")
    made = _output(git_dir, *identity, "commit-tree", tree, "-m", message, limit=limit)
    derived = made.decode("ascii").strip()
    checkout = ("checkout", "--quiet", "--force", "--detach", derived)
    _git(git_dir, *checkout, work_tree=work_tree, limit=limit)
    return derived


def read_patched_file(
    git_dir: Path, commit: str, patch: Path, name: str, *, max_bytes: int
) -> bytes | None:
    """The file ``name`` as the untrusted ``patch`` leaves it in ``commit``; nothing else of the
    patch is looked at. Replaces the index of the repository."""
    limit = _Limit(MAX_READ_SECONDS, f"reading {name} from the patch")
    _git(git_dir, "read-tree", commit, limit=limit)
    _git(git_dir, *_APPLY, f"--include={name}", str(patch.absolute()), limit=limit)
    tree = _output(git_dir, "write-tree", limit=limit).decode("ascii").strip()
    return read_start_file(git_dir, tree, name, max_bytes=max_bytes)


def patch_applies(git_dir: Path, commit: str, patch: Path) -> bool:
    """Whether ``patch`` applies to ``commit``. Replaces the index of the repository."""
    limit = _Limit(MAX_UNPACK_SECONDS, "checking the patch")
    _git(git_dir, "read-tree", commit, limit=limit)
    try:
        _git(git_dir, "apply", "--cached", "--check", str(patch.absolute()), limit=limit)
    except GitError:
        return False
    return True


def remove_directory(directory: Path) -> None:
    """Delete a directory of the hand-over storage, if it is there. Raises OSError.

    A package fetch that was taken over can leave directories thousands of levels deep, and
    ``shutil.rmtree`` keeps an open file and the full path for each level."""
    while not _remove_if_empty(directory):
        with contextlib.suppress(FileNotFoundError), _opened(directory) as top:
            _Emptying(top).run()


class _Emptying:
    """Empties the open directory ``top`` with a few open files, however deep it is: what lies
    deeper than ``_LEVELS`` is moved up to the top, and emptied from there."""

    _LEVELS = 10

    def __init__(self, top: int) -> None:
        self._top = top
        self._prefix = f".deleting-{secrets.token_hex(8)}-"
        self._moved = 0
        self._deleted = 0
        self._not_moved: OSError | None = None

    def run(self) -> None:
        self._empty(self._top, self._LEVELS)
        # By name, because listing the top again and again takes long when it held many files.
        emptied = 0
        while emptied < self._moved:
            self._remove(f"{self._prefix}{emptied}", self._top, self._LEVELS)
            emptied += 1
        # On a full disk there may be no room for another name at the top. What was deleted or
        # moved made some, so the caller's next try gets further.
        if self._not_moved is not None and self._deleted + self._moved == 0:
            raise self._not_moved

    def _empty(self, directory: int, levels: int) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(entry.name, dir_fd=directory)
                    self._deleted += 1
                elif not entry.name.startswith(self._prefix):
                    self._remove(entry.name, directory, levels)

    def _remove(self, name: str, parent: int, levels: int) -> None:
        if not _remove_if_empty(name, parent):
            if levels == 0:
                self._move_up(name, parent)
                return
            with contextlib.suppress(FileNotFoundError), _opened(name, parent) as directory:
                self._empty(directory, levels - 1)
            if not _remove_if_empty(name, parent):
                return  # something in it could not be moved
        self._deleted += 1

    def _move_up(self, name: str, parent: int) -> None:
        target = f"{self._prefix}{self._moved}"
        try:
            os.rename(name, target, src_dir_fd=parent, dst_dir_fd=self._top)
        except OSError as error:
            if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            self._not_moved = error
        else:
            self._moved += 1


def _remove_if_empty(directory: Path | str, parent: int | None = None) -> bool:
    """Whether it is gone now. An empty one can be the kubelet's, made for a pod whose
    workspace was already gone: it is root's, so it can be deleted but not looked into."""
    try:
        os.rmdir(directory, dir_fd=parent)
    except FileNotFoundError:
        return True
    except OSError as error:
        if error.errno != errno.ENOTEMPTY:
            raise
        return False
    return True


@contextlib.contextmanager
def _opened(directory: Path | str, parent: int | None = None) -> Generator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(directory, flags, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _init(git_dir: Path, commit: str, limit: _Limit, work_tree: Path | None = None) -> None:
    """A repository without hooks, configuration or content, in which ``commit`` has no
    parents."""
    object_format = "sha256" if len(commit) == 64 else "sha1"
    options = ("--quiet", "--template=", "--initial-branch=amp-base")
    bare = () if work_tree is not None else ("--bare",)
    init = ("init", *options, *bare, f"--object-format={object_format}")
    _git(git_dir, *init, work_tree=work_tree, limit=limit)
    (git_dir / "shallow").write_text(f"{commit}\n")


def _check_size(git_dir: Path, commit: str, max_bytes: int, max_files: int, limit: _Limit) -> None:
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
    git_dir: Path,
    *args: str,
    work_tree: Path | None = None,
    limit: _Limit,
    environment: Mapping[str, str] = MappingProxyType({}),
) -> None:
    cwd = git_dir.parent if work_tree is None else work_tree
    command = _command(git_dir, args, work_tree)
    _run(command, _step(args), cwd, git_dir.parent, limit, environment)


def _step(args: tuple[str, ...]) -> str:
    """The git command in ``args``, for a message."""
    return next(arg for arg in args if arg != "-c" and "=" not in arg)


def _output(git_dir: Path, *args: str, limit: _Limit) -> bytes:
    """What a git command that says little prints."""
    return _run(_command(git_dir, args, None), _step(args), git_dir.parent, git_dir.parent, limit)


def _run(
    command: list[str],
    step: str,
    cwd: Path,
    home: Path,
    limit: _Limit,
    environment: Mapping[str, str] = MappingProxyType({}),
) -> bytes:
    """Run a git command, until ``limit``; what it printed, which is held in memory."""
    process = subprocess.Popen(  # noqa: S603 - fixed git arguments
        command,
        cwd=cwd,
        env={**_environment(home), **environment},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = _wait(process, limit)
    finally:
        _end(process)
    if process.returncode != 0:
        raise GitError(f"git {step} failed: {stderr.decode(errors='replace').strip()}")
    return stdout


def _wait(process: "subprocess.Popen[bytes]", limit: _Limit) -> tuple[bytes, bytes]:
    """What ``process`` wrote to its stdout and stderr, if they are pipes, once it has
    ended."""
    while True:
        limit.check()
        with contextlib.suppress(subprocess.TimeoutExpired):
            return process.communicate(timeout=_POLL_S)


@contextlib.contextmanager
def _reading(git_dir: Path, args: tuple[str, ...], limit: _Limit) -> Generator[Iterator[str]]:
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
    readable = select.poll()
    readable.register(output, select.POLLIN)

    def items() -> Iterator[str]:
        rest = b""
        while True:
            limit.check()
            if not readable.poll(_POLL_S * 1000):
                continue
            chunk = os.read(output.fileno(), 64 * 1024)
            if not chunk:
                return
            *complete, rest = (rest + chunk).split(b"\0")
            yield from (item.decode("ascii") for item in complete)

    try:
        yield items()
        _wait(process, limit)
        if process.returncode != 0:
            raise GitError(f"git {args[0]} failed")
    finally:
        output.close()
        _end(process)


def _end(process: "subprocess.Popen[bytes]") -> None:
    """Stop a git that still runs, with the helpers it started."""
    if process.returncode is None:  # not reaped yet, so its group's id is still its own
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    for pipe in (process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()
