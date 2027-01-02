"""The start commit on its way into a box: packed without history, unpacked as untrusted.

What the bundle holds is looked up in the bundle itself, with git's own plumbing, and the
hostile bundles are built the same way, not with the code under test.
"""

import contextlib
import hashlib
import os
import shutil
import signal
import socket
import stat
import subprocess
import threading
import zlib
from pathlib import Path
from typing import Any

import pytest
from amp_sandbox.backend import AgentDefinition, BackendError, RunRequest, SandboxGoneError
from amp_sandbox.repository_config import CONFIG_NAME, EXAMPLE, MICROBOX_POLICY
from amp_sandbox.testing.contract import git
from amp_sandbox.workspace import (
    MAX_FILES,
    MAX_UNPACK_SECONDS,
    MAX_UNPACKED_BYTES,
    BundleError,
    GitError,
    StartFileError,
    WorkspaceTooLargeError,
    bundle_commit,
    bundle_start_commit,
    commit_with_patch,
    read_patched_file,
    unpack_start_commit,
    workspace_bundle,
)

OLD_SECRET = "dummy-old-secret-0000"  # noqa: S105 - planted, an obvious dummy
AUTHOR = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "--all")
    git(repo, *AUTHOR, "commit", "--quiet", "--message", message)
    return git(repo, "rev-parse", "HEAD").strip()


def new_repository(directory: Path, *options: str) -> Path:
    directory.mkdir()
    git(directory, "init", "--quiet", "--initial-branch=main", *options)
    return directory


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository whose first commit holds a secret that its second one removes."""
    repo = new_repository(tmp_path / "repo")
    (repo / "config.env").write_text(f"TOKEN={OLD_SECRET}\n")
    commit(repo, f"oops {OLD_SECRET}")
    (repo / "config.env").write_text("TOKEN=\n")
    (repo / "src").mkdir()
    (repo / "src" / "main.py").write_text("print('hello')\n")
    (repo / "link").symlink_to("src/main.py")
    commit(repo, "clean")
    return repo


def pack(repo: Path, revision: str, bundle: Path) -> str:
    start = git(repo, "rev-parse", revision).strip()
    bundle_start_commit(repo / ".git" / "objects", start, bundle)
    return start


def unpack(bundle: Path, start: str, directory: Path, **limits: Any) -> Path:
    work_tree = directory / "work"
    work_tree.mkdir(parents=True)
    unpack_start_commit(bundle, start, git_dir=directory / "git", work_tree=work_tree, **limits)
    return work_tree


def everything_in(git_dir: Path) -> bytes:
    """Every object and every file git keeps next to them, decompressed."""
    objects = subprocess.run(  # noqa: S603
        ["git", "--git-dir", str(git_dir), "cat-file", "--batch-all-objects", "--batch"],  # noqa: S607
        check=True,
        capture_output=True,
    ).stdout
    files = [p.read_bytes() for p in sorted(git_dir.rglob("*")) if p.is_file()]
    return b"\n".join([objects, *files])


# --- What is handed over ------------------------------------------------------------------


def test_the_start_commit_arrives_with_its_files_and_its_id(repo: Path, tmp_path: Path) -> None:
    bundle = tmp_path / "w.bundle"

    start = pack(repo, "HEAD", bundle)
    work = unpack(bundle, start, tmp_path / "box")

    assert bundle_commit(bundle) == start
    head = git(tmp_path, "--git-dir", str(tmp_path / "box" / "git"), "rev-parse", "HEAD")
    assert head.strip() == start
    assert (work / "src" / "main.py").read_text() == "print('hello')\n"
    assert (work / "link").readlink() == Path("src/main.py")


def test_nothing_of_the_history_or_of_the_repositorys_own_state_travels(
    repo: Path, tmp_path: Path
) -> None:
    """Objects, reflogs, packed refs, tags, stashes, notes, configuration, hooks, submodules."""
    secret = OLD_SECRET.encode()
    module = new_repository(tmp_path / "module")
    (module / "m").write_text(f"{OLD_SECRET}-in-submodule\n")
    commit(module, "module")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(module), "sub")
    commit(repo, "with a submodule")
    git(repo, "tag", "old", "HEAD~2")
    git(repo, "branch", f"feature-{OLD_SECRET}", "HEAD~2")
    git(repo, *AUTHOR, "notes", "add", "--message", OLD_SECRET, "HEAD")
    (repo / "config.env").write_text(f"stashed={OLD_SECRET}\n")
    git(repo, *AUTHOR, "stash", "--quiet")
    git(repo, "config", "http.extraHeader", f"Authorization: Bearer {OLD_SECRET}")
    git(repo, "remote", "add", "origin", f"https://user:{OLD_SECRET}@git.example.invalid/x.git")
    (repo / ".git" / "hooks").mkdir(exist_ok=True)
    (repo / ".git" / "hooks" / "post-checkout").write_text(f"#!/bin/sh\necho {OLD_SECRET}\n")
    git(repo, "gc", "--quiet")
    # The check itself finds the secret where it is.
    assert secret in everything_in(repo / ".git")

    bundle = tmp_path / "w.bundle"
    start = pack(repo, "HEAD", bundle)
    unpack(bundle, start, tmp_path / "box")

    received = tmp_path / "box" / "git"
    assert secret not in everything_in(received)
    assert secret not in bundle.read_bytes()
    commits = git(
        tmp_path, "--git-dir", str(received), "cat-file", "--batch-all-objects", "--batch-check"
    )
    assert [line for line in commits.splitlines() if " commit " in line] == [
        line for line in commits.splitlines() if line.startswith(start)
    ]
    assert not (received / "hooks").exists()
    assert not (received / "modules").exists()


def test_packing_leaves_the_repository_as_it_was(repo: Path, tmp_path: Path) -> None:
    before = {p: p.read_bytes() for p in (repo / ".git").rglob("*") if p.is_file()}

    pack(repo, "HEAD", tmp_path / "w.bundle")

    assert {p: p.read_bytes() for p in (repo / ".git").rglob("*") if p.is_file()} == before


def test_an_older_commit_can_be_the_start_commit(repo: Path, tmp_path: Path) -> None:
    start = pack(repo, "HEAD~1", tmp_path / "w.bundle")

    work = unpack(tmp_path / "w.bundle", start, tmp_path / "box")

    assert not (work / "src").exists()


def test_a_replaced_commit_travels_as_it_is_not_as_its_replacement(
    repo: Path, tmp_path: Path
) -> None:
    git(repo, "replace", "HEAD", "HEAD~1")

    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    work = unpack(tmp_path / "w.bundle", start, tmp_path / "box")

    assert (work / "config.env").read_text() == "TOKEN=\n"


def test_a_sha256_repository_can_be_handed_over(tmp_path: Path) -> None:
    repo = new_repository(tmp_path / "repo", "--object-format=sha256")
    (repo / "a").write_text("a\n")
    commit(repo, "one")

    start = pack(repo, "HEAD", tmp_path / "w.bundle")

    assert len(start) == 64
    assert bundle_commit(tmp_path / "w.bundle") == start
    assert (unpack(tmp_path / "w.bundle", start, tmp_path / "box") / "a").read_text() == "a\n"


def test_an_object_that_is_no_commit_is_refused(repo: Path, tmp_path: Path) -> None:
    tree = git(repo, "rev-parse", "HEAD^{tree}").strip()

    with pytest.raises(GitError):
        bundle_start_commit(repo / ".git" / "objects", tree, tmp_path / "w.bundle")


# --- What arrives is untrusted ------------------------------------------------------------


def header(*lines: str) -> bytes:
    return "".join(f"{line}\n" for line in lines).encode()


ID = "a" * 40


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"\x1f\x8b not git at all", id="not-a-bundle"),
        pytest.param(header("# v2 git bundle"), id="ends-in-the-header"),
        pytest.param(header("# v2 git bundle", ""), id="no-ref"),
        pytest.param(header("# v2 git bundle", f"{ID} refs/heads/main", "") + b"PACK", id="ref"),
        pytest.param(
            header("# v2 git bundle", f"{ID} refs/amp/base", f"{ID} refs/heads/x", "") + b"PACK",
            id="second-ref",
        ),
        pytest.param(
            header("# v2 git bundle", f"-{ID} old", f"{ID} refs/amp/base", "") + b"PACK",
            id="needs-other-commits",
        ),
        pytest.param(
            header("# v3 git bundle", "@filter=blob:none", f"{ID} refs/amp/base", "") + b"PACK",
            id="partial",
        ),
        pytest.param(header("# v2 git bundle", "main refs/amp/base", "") + b"PACK", id="no-id"),
        pytest.param(header("# v2 git bundle", f"{ID} refs/amp/base", "") + b"none", id="no-pack"),
        pytest.param(header("# v2 git bundle", "x" * 100_000), id="endless-line"),
    ],
)
def test_a_file_that_is_not_a_bundle_of_one_start_commit_is_refused(
    tmp_path: Path, content: bytes
) -> None:
    bundle = tmp_path / "w.bundle"
    bundle.write_bytes(content)

    with pytest.raises(BundleError):
        bundle_commit(bundle)


def test_a_bundle_of_another_commit_than_the_runs_is_refused(repo: Path, tmp_path: Path) -> None:
    pack(repo, "HEAD", tmp_path / "w.bundle")
    other = git(repo, "rev-parse", "HEAD~1").strip()

    with pytest.raises(BackendError):
        unpack(tmp_path / "w.bundle", other, tmp_path / "box")


def test_a_damaged_bundle_is_refused(repo: Path, tmp_path: Path) -> None:
    bundle = tmp_path / "w.bundle"
    start = pack(repo, "HEAD", bundle)
    bundle.write_bytes(bundle.read_bytes()[:-30])

    with pytest.raises(BackendError):
        unpack(bundle, start, tmp_path / "box")


def hash_object(repo: Path, kind: str, content: bytes) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", "hash-object", "-t", kind, "-w", "--stdin", "--literally"],  # noqa: S607
        cwd=repo,
        input=content,
        check=True,
        capture_output=True,
    )
    return done.stdout.decode().strip()


def bundle_of_tree(repo: Path, tree: str, bundle: Path) -> str:
    """A bundle of a commit with ``tree``, written by git without any check of the tree."""
    start = git(repo, *AUTHOR, "commit-tree", tree, "-m", "hostile").strip()
    git(repo, "update-ref", "refs/amp/base", start)
    git(repo, "bundle", "create", "--quiet", str(bundle), "refs/amp/base")
    return start


def entry(mode: str, name: str, oid: str) -> bytes:
    return f"{mode} {name}\0".encode() + bytes.fromhex(oid)


@pytest.mark.parametrize(
    "name", ["../escaped", "/escaped", "..", ".git", ".GIT", "a/../../escaped"]
)
def test_a_path_that_leads_out_of_the_workspace_is_refused(tmp_path: Path, name: str) -> None:
    repo = new_repository(tmp_path / "repo")
    blob = hash_object(repo, "blob", b"escaped\n")
    tree = hash_object(repo, "tree", entry("100644", name, blob))
    start = bundle_of_tree(repo, tree, tmp_path / "w.bundle")

    with pytest.raises(BackendError):
        unpack(tmp_path / "w.bundle", start, tmp_path / "box")

    assert not list(tmp_path.rglob("escaped"))


def test_a_file_is_not_written_through_a_link_of_the_same_workspace(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = new_repository(tmp_path / "repo")
    link = hash_object(repo, "blob", str(outside).encode())
    blob = hash_object(repo, "blob", b"escaped\n")
    folder = hash_object(repo, "tree", entry("100644", "escaped", blob))
    tree = hash_object(repo, "tree", entry("120000", "a", link) + entry("40000", "a", folder))
    start = bundle_of_tree(repo, tree, tmp_path / "w.bundle")

    # Newer versions of git refuse two entries of one name, older ones keep one of the two.
    with contextlib.suppress(GitError):
        unpack(tmp_path / "w.bundle", start, tmp_path / "box")

    assert not list(outside.iterdir())


@pytest.mark.parametrize("mode", ["20666", "60660", "10644", "140777", "104755"])
def test_a_special_file_never_appears(tmp_path: Path, mode: str) -> None:
    """A device, a FIFO, a socket, a set-user-id bit: git has no such entry, whatever a
    tree says."""
    repo = new_repository(tmp_path / "repo")
    blob = hash_object(repo, "blob", b"")
    tree = hash_object(repo, "tree", entry(mode, "special", blob))
    start = bundle_of_tree(repo, tree, tmp_path / "w.bundle")

    work = unpack(tmp_path / "w.bundle", start, tmp_path / "box")

    status = (work / "special").lstat().st_mode
    assert stat.S_ISREG(status) or stat.S_ISDIR(status)
    assert not status & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)


def test_a_workspace_that_unpacks_to_more_than_the_limit_is_refused_before_it_is_written(
    tmp_path: Path,
) -> None:
    repo = new_repository(tmp_path / "repo")
    (repo / "zeros").write_bytes(bytes(5_000_000))
    start = commit(repo, "zeros")
    bundle = tmp_path / "w.bundle"
    bundle_start_commit(repo / ".git" / "objects", start, bundle)
    assert bundle.stat().st_size < 50_000

    with pytest.raises(WorkspaceTooLargeError, match="4000000"):
        unpack(bundle, start, tmp_path / "box", max_bytes=4_000_000)
    assert not list((tmp_path / "box" / "work").iterdir())

    assert unpack(bundle, start, tmp_path / "fits", max_bytes=5_000_000)


def test_a_small_tree_that_names_countless_files_is_refused(tmp_path: Path) -> None:
    """The same empty file 10^8 times, through trees that repeat each other: a few hundred
    bytes, which must not be walked to the end."""
    repo = new_repository(tmp_path / "repo")
    oid, mode = hash_object(repo, "blob", b""), "100644"
    for _ in range(8):
        oid = hash_object(repo, "tree", b"".join(entry(mode, f"d{i}", oid) for i in range(10)))
        mode = "40000"
    start = bundle_of_tree(repo, oid, tmp_path / "w.bundle")

    with pytest.raises(WorkspaceTooLargeError, match="files"):
        unpack(tmp_path / "w.bundle", start, tmp_path / "box")


@pytest.fixture
def countless(tmp_path: Path) -> tuple[Path, str]:
    """A bundle of 10^12 directories without a file, in a few hundred bytes, and its commit."""
    repo = new_repository(tmp_path / "countless")
    oid = hash_object(repo, "tree", b"")
    for _ in range(12):
        oid = hash_object(repo, "tree", b"".join(entry("40000", f"d{i}", oid) for i in range(10)))
    bundle = tmp_path / "countless.bundle"
    start = bundle_of_tree(repo, oid, bundle)
    assert bundle.stat().st_size < 2_000
    return bundle, start


def test_a_small_tree_of_countless_empty_directories_is_refused(
    countless: tuple[Path, str], tmp_path: Path
) -> None:
    """git lists no directory unless it is asked to, so a check that counts files alone would
    walk them all."""
    with pytest.raises(WorkspaceTooLargeError, match="directories"):
        unpack(*countless, tmp_path / "box")


def request_for(repository: str, base_commit: str) -> RunRequest:
    return RunRequest(
        run_id="r",
        agent=AgentDefinition("claude-code", "microbox-claude", ("offline",), "key-proxy"),
        workspace_repository=repository,
        base_commit=base_commit,
        task="true",
    )


def test_a_repository_that_takes_too_long_to_fetch_is_given_up(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"git://127.0.0.1:{silent.getsockname()[1]}/repository"
        with (
            pytest.raises(WorkspaceTooLargeError, match="1 seconds"),
            workspace_bundle(request_for(url, ID), 1024, max_seconds=1),
        ):
            pass


@pytest.mark.parametrize("spelling", ["{}", "file://{}"])
def test_a_bundle_is_no_repository_to_fetch(repo: Path, tmp_path: Path, spelling: str) -> None:
    """git would clone one. A bundle is what a caller hands over, so only
    ``unpack_start_commit`` reads it."""
    bundle = tmp_path / "w.bundle"
    git(repo, "bundle", "create", "--quiet", str(bundle), "main")
    request = request_for(spelling.format(bundle), git(repo, "rev-parse", "HEAD").strip())

    with pytest.raises(GitError), workspace_bundle(request, 1024 * 1024):
        pass


def added(path: str, content: str, mode: str = "100644") -> str:
    """The patch that adds a file of one line."""
    return (
        f"diff --git a/{path} b/{path}\nnew file mode {mode}\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1 @@\n+{content}\n"
    )


def test_a_patch_makes_a_commit_of_its_own(repo: Path, tmp_path: Path) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    work = unpack(tmp_path / "w.bundle", start, tmp_path / "box")
    (tmp_path / "patch").write_text(added("new.txt", "new"))

    made = commit_with_patch(tmp_path / "box" / "git", work, start, tmp_path / "patch")

    assert made != start
    assert (work / "new.txt").read_text() == "new\n"
    assert (work / "src" / "main.py").exists()


@pytest.mark.parametrize("path", ["../out", ".git/config", "a/../../out", "/tmp/out"])  # noqa: S108
def test_a_patch_cannot_lead_out_of_the_workspace(repo: Path, tmp_path: Path, path: str) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    work = unpack(tmp_path / "w.bundle", start, tmp_path / "box")
    (tmp_path / "patch").write_text(added(path, "owned"))

    with pytest.raises(GitError, match="the patch does not apply"):
        commit_with_patch(tmp_path / "box" / "git", work, start, tmp_path / "patch")


def test_a_file_is_read_from_a_patch_without_the_rest_of_it(repo: Path, tmp_path: Path) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    unpack(tmp_path / "w.bundle", start, tmp_path / "box")
    git_dir = tmp_path / "box" / "git"
    (tmp_path / "patch").write_text(added("dir/report", "all well") + added("big", "x" * 5000))

    def read(name: str, max_bytes: int = 100) -> bytes | None:
        return read_patched_file(git_dir, start, tmp_path / "patch", name, max_bytes=max_bytes)

    assert read("dir/report") == b"all well\n"
    with pytest.raises(StartFileError):
        read("big")
    (tmp_path / "patch").write_text(added("dir/report", "/etc/passwd", mode="120000"))
    with pytest.raises(StartFileError):
        read("dir/report")


def number(value: int) -> bytes:
    """As git writes sizes in a delta: seven bits a byte, the lowest first."""
    encoded = bytearray()
    while value > 0x7F:
        encoded.append(value & 0x7F | 0x80)
        value >>= 7
    return bytes([*encoded, value])


def packed(kind: int, content: bytes, base: bytes = b"") -> bytes:
    """An object of a git pack; ``base`` is the id of the object a delta (7) builds on."""
    size = len(content)
    first = kind << 4 | size & 0x0F
    head = bytes([first | 0x80]) + number(size >> 4) if size > 0x0F else bytes([first])
    return head + base + zlib.compress(content)


@pytest.fixture
def slow(tmp_path: Path) -> tuple[Path, str]:
    """A small bundle that takes long to read, and its commit. A thousand objects of 64 MB,
    each a few bytes that say "the first one again": git writes out and hashes every one
    before anything can be counted."""
    repo = new_repository(tmp_path / "slow")
    start = git(
        repo, *AUTHOR, "commit-tree", hash_object(repo, "tree", b""), "-m", "hostile"
    ).strip()
    commit_object = git(repo, "cat-file", "commit", start).encode()
    size, step = 64 * 1024 * 1024, 0x800000
    zeros = bytes(size)
    base = hashlib.sha1(b"blob %d\0" % size + zeros, usedforsecurity=False).digest()
    # Copy `step` bytes from offset 0, as often as it takes, after four bytes of its own.
    copies = (b"\xc0" + bytes([step >> 16])) * (size // step)
    deltas = [
        packed(7, number(size) + number(size + 4) + b"\x04" + i.to_bytes(4, "big") + copies, base)
        for i in range(1000)
    ]
    objects = [packed(1, commit_object), packed(2, b""), packed(3, zeros), *deltas]
    pack = b"PACK" + (2).to_bytes(4, "big") + len(objects).to_bytes(4, "big") + b"".join(objects)
    bundle = tmp_path / "slow.bundle"
    trailer = hashlib.sha1(pack, usedforsecurity=False).digest()
    bundle.write_bytes(header("# v2 git bundle", f"{start} refs/amp/base", "") + pack + trailer)
    assert bundle.stat().st_size < 200_000
    return bundle, start


def test_a_small_bundle_that_takes_too_long_to_read_is_refused(
    slow: tuple[Path, str], tmp_path: Path
) -> None:
    with pytest.raises(WorkspaceTooLargeError, match="1 seconds"):
        unpack(*slow, tmp_path / "box", max_seconds=1)


def test_a_kill_ends_the_unpacking(slow: tuple[Path, str], tmp_path: Path) -> None:
    stopped = threading.Event()
    threading.Timer(0.5, stopped.set).start()

    with pytest.raises(SandboxGoneError):
        unpack(*slow, tmp_path / "box", stopped=stopped)


# --- The same in lite mode's container ----------------------------------------------------

PREPARE = Path(__file__).parents[3] / "workers/sandbox/container/amp-sandbox-prepare"
WORKER = Path(__file__).parents[3] / "workers/sandbox/src/index.ts"


def test_lite_modes_box_unpacks_no_more_than_full_modes() -> None:
    """The container has no AMP code: its script repeats the limits."""
    text = PREPARE.read_text(encoding="utf-8")

    assert f"files > {MAX_FILES} || bytes > {MAX_UNPACKED_BYTES} " in text
    assert f"date +%s) + {MAX_UNPACK_SECONDS}))" in text


class LiteBox:
    """Runs the container's own script outside of it: with directories of the test's, with
    stand-ins for what only a container has, and with ``seconds`` to unpack."""

    def __init__(self, root: Path, seconds: int) -> None:
        self.work = root / "workspace"
        self.toolchains = root / "toolchains"
        self._root, self._bin = root, root / "bin"
        for directory in (self.work, self._bin, root / "opt"):
            directory.mkdir(parents=True)
        (root / "ca.crt").write_text("dummy")
        # curl's 7: the sidecar's control port is refused.
        for name, code in (("curl", 7), ("update-ca-certificates", 0), ("chown", 0)):
            self.stand_in(name, f"exit {code}")
        text = PREPARE.read_text(encoding="utf-8")
        for here, there in {
            "\nPATH=": f"\nPATH={self._bin}:",
            "/opt/amp/": f"{root}/opt/",
            "--work-tree=/workspace": f"--work-tree={self.work}",
            "cd /workspace": f"cd {self.work}",
            "=/opt/microbox/toolchains\n": f"={self.toolchains}\n",
            "/etc/profile.d/": f"{root}/",
            "/etc/cloudflare/certs/cloudflare-containers-ca.crt": f"{root}/ca.crt",
            f" + {MAX_UNPACK_SECONDS}))": f" + {seconds}))",
        }.items():
            assert here in text
            text = text.replace(here, there)
        self._script = root / "prepare"
        self._script.write_text(text, encoding="utf-8")

    def stand_in(self, name: str, script: str) -> None:
        (self._bin / name).write_text(f"#!/bin/sh\n{script}\n")
        (self._bin / name).chmod(0o755)

    def prepare(self, bundle: Path, start: str, *check: str, **said: str) -> tuple[int, str]:
        """Run it with what the Worker says: ``check`` as arguments, ``said`` as variables."""
        with bundle.open("rb") as content:
            process = subprocess.Popen(  # noqa: S603
                ["/bin/sh", str(self._script), start, *check],
                env={**os.environ, **said},
                stdin=content,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        try:
            _, stderr = process.communicate(timeout=30)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        return process.returncode, stderr


@pytest.fixture
def lite_box(tmp_path: Path) -> LiteBox:
    return LiteBox(tmp_path / "lite", seconds=60)


@pytest.fixture
def hurried_lite_box(tmp_path: Path) -> LiteBox:
    return LiteBox(tmp_path / "lite", seconds=1)


def test_lite_modes_box_checks_out_the_start_commit(
    lite_box: LiteBox, repo: Path, tmp_path: Path
) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")

    assert lite_box.prepare(tmp_path / "w.bundle", start) == (0, "")
    assert (lite_box.work / "src" / "main.py").read_text() == "print('hello')\n"


@pytest.mark.parametrize("name", [CONFIG_NAME, MICROBOX_POLICY])
def test_lite_modes_box_refuses_a_config_that_the_service_could_not_read(
    lite_box: LiteBox, repo: Path, tmp_path: Path, name: str
) -> None:
    (repo / name).write_text(EXAMPLE)
    start = commit(repo, "configured")
    pack(repo, start, tmp_path / "w.bundle")

    code, stderr = lite_box.prepare(tmp_path / "w.bundle", start)

    assert code == 6
    assert f'{code}: "repository_config"' in WORKER.read_text(encoding="utf-8")
    assert f"{name} cannot be read in lite mode" in stderr
    assert not any(lite_box.work.iterdir())


def test_lite_modes_box_refuses_a_toolchain_it_has_not_and_opens_the_named_one(
    lite_box: LiteBox, repo: Path, tmp_path: Path
) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    for toolchain in ("node/22.24.0", "python/3.13.18"):
        (lite_box.toolchains / toolchain).mkdir(parents=True)
    for name in ("node", "python"):
        (lite_box.toolchains / name).chmod(0o700)

    code, stderr = lite_box.prepare(
        tmp_path / "w.bundle", start, AMP_TOOLCHAINS="node@22.24.0 python@3.13.1"
    )

    assert code == 7
    assert f'{code}: "toolchain"' in WORKER.read_text(encoding="utf-8")
    assert "`python@3.13.1` is not available (available: node@22.24.0, python@3.13.18)" in stderr
    named = lite_box.prepare(tmp_path / "w.bundle", start, AMP_TOOLCHAINS="python@3.13.18")
    assert named == (0, "")
    assert stat.S_IMODE((lite_box.toolchains / "python").stat().st_mode) == 0o755


def test_lite_modes_box_opens_one_version_and_leaves_the_other_closed(
    lite_box: LiteBox, repo: Path, tmp_path: Path
) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    rust = lite_box.toolchains / "rust"
    for version in ("1.97.0", "1.100.1"):
        (rust / version).mkdir(parents=True)
        (rust / version).chmod(0o700)
    rust.chmod(0o700)

    assert lite_box.prepare(tmp_path / "w.bundle", start, AMP_TOOLCHAINS="rust@1.100.1") == (0, "")

    modes = {path.name: stat.S_IMODE(path.stat().st_mode) for path in (rust, *rust.iterdir())}
    assert modes == {"rust": 0o755, "1.100.1": 0o755, "1.97.0": 0o700}


def test_lite_modes_check_box_has_the_patch_and_the_checks(
    lite_box: LiteBox, repo: Path, tmp_path: Path
) -> None:
    (repo / MICROBOX_POLICY).write_text("# the repository's\n")
    start = commit(repo, "with a policy")
    pack(repo, start, tmp_path / "w.bundle")
    patch = added("new.txt", "new").encode()
    stdin = tmp_path / "stdin"
    stdin.write_bytes(patch + (tmp_path / "w.bundle").read_bytes())

    done = lite_box.prepare(
        stdin,
        start,
        ".amp-checks-0123456789abcdef",
        "exit 1",
        "echo 'a b'",
        AMP_PATCH_BYTES=str(len(patch)),
        AMP_CONFIG="read",
    )

    assert done == (0, "")
    assert (lite_box.work / "new.txt").read_text() == "new\n"
    assert not (lite_box.work / MICROBOX_POLICY).exists()
    ours = {
        file.name: file.read_text()
        for file in (lite_box.work / ".amp-checks-0123456789abcdef").iterdir()
    }
    assert ours == {
        "0": "exit 1",
        "1": "echo 'a b'",
        "report": "",
        "policy": "# the repository's\n",
    }


def test_lite_modes_check_box_refuses_a_patch_that_leads_out_of_the_workspace(
    lite_box: LiteBox, repo: Path, tmp_path: Path
) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    patch = added("../out.txt", "new").encode()
    stdin = tmp_path / "stdin"
    stdin.write_bytes(patch + (tmp_path / "w.bundle").read_bytes())

    code, stderr = lite_box.prepare(
        stdin, start, ".amp-checks-0123456789abcdef", "true", AMP_PATCH_BYTES=str(len(patch))
    )

    assert code != 0
    assert "invalid path" in stderr
    assert not (lite_box.work.parent / "out.txt").exists()


def test_lite_modes_box_gives_up_a_bundle_that_takes_too_long(
    hurried_lite_box: LiteBox, slow: tuple[Path, str]
) -> None:
    code, stderr = hurried_lite_box.prepare(*slow)

    assert code == 124
    assert "takes more than 240 seconds" in stderr


@pytest.mark.parametrize("step", ["fetch", "ls-tree", "checkout"])
def test_every_step_of_unpacking_in_lite_modes_box_ends_with_the_time(
    hurried_lite_box: LiteBox, repo: Path, tmp_path: Path, step: str
) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    hurried_lite_box.stand_in(
        "git", f'case " $* " in *" {step} "*) sleep 60 ;; esac\nexec {shutil.which("git")} "$@"'
    )

    code, stderr = hurried_lite_box.prepare(tmp_path / "w.bundle", start)

    assert code == 124
    assert "takes more than 240 seconds" in stderr
    assert "unpacks to more" not in stderr


def test_lite_modes_box_does_not_call_a_failure_of_git_too_large(
    lite_box: LiteBox, repo: Path, tmp_path: Path
) -> None:
    start = pack(repo, "HEAD", tmp_path / "w.bundle")
    lite_box.stand_in(
        "git",
        'case " $* " in *" ls-tree "*) echo "fatal: broken" >&2; exit 128 ;; esac\n'
        f'exec {shutil.which("git")} "$@"',
    )

    code, stderr = lite_box.prepare(tmp_path / "w.bundle", start)

    assert code != 0
    assert "fatal: broken" in stderr
    assert "unpacks to more" not in stderr


def test_lite_modes_box_refuses_a_small_tree_of_countless_empty_directories(
    lite_box: LiteBox, countless: tuple[Path, str]
) -> None:
    code, stderr = lite_box.prepare(*countless)

    assert code == 5
    assert "unpacks to more" in stderr
