"""The folder of prepared packages that a box is given, and what a box says about them (T1)."""

import hashlib
import os
import threading
from pathlib import Path

import pytest
from amp_sandbox import package_folder
from amp_sandbox.backend import SandboxGoneError
from amp_sandbox.lockfiles import LockedPackage
from amp_sandbox.package_fetch import PackageError
from amp_sandbox.package_folder import prepare_folder, problem_message

CONTENT = b"content"
SHA256 = hashlib.sha256(CONTENT).hexdigest()
SHA512 = hashlib.sha512(CONTENT).hexdigest()
WHEEL = LockedPackage(
    "python", "a", "1.0", "https://files.pythonhosted.org/a-1.0-py3-none-any.whl", "sha256", SHA256
)
NPM = LockedPackage(
    "node", "@s/b", "2.0.0", "https://registry.npmjs.org/@s/b/-/b-2.0.0.tgz", "sha512", SHA512
)
CRATE = LockedPackage(
    "rust", "c", "3.0.0+x", "https://static.crates.io/crates/c/c-3.0.0%2Bx.crate", "sha256", SHA256
)


@pytest.fixture
def fetched(tmp_path: Path) -> Path:
    directory = tmp_path / "fetched"
    directory.mkdir()
    for package in (WHEEL, NPM):
        (directory / package.stored_name).write_bytes(CONTENT)
    return directory


def test_each_package_is_where_its_package_manager_looks(fetched: Path, tmp_path: Path) -> None:
    folder = tmp_path / "folder"

    prepare_folder(
        [WHEEL, NPM, CRATE], ["uv.lock", "web/package-lock.json", "Cargo.lock"], fetched, folder
    )

    files = {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and path.relative_to(folder).parts[0] != "amp"
    }
    assert files == {
        "python/a-1.0-py3-none-any.whl": CONTENT,
        "python/requirements.txt": f"a==1.0 --hash=sha256:{SHA256}\n".encode(),
        f"node/cache/_cacache/content-v2/sha512/{SHA512[:2]}/{SHA512[2:4]}/{SHA512[4:]}": CONTENT,
        "node/projects.txt": b"./web/\n",
        "rust/c-3.0.0+x.crate": CONTENT,
        "rust/crates.txt": f"c 3.0.0+x {SHA256}\n".encode(),
    }
    # agent-microbox refuses links, and files with another name.
    assert all(p.stat().st_nlink == 1 for p in folder.rglob("*") if p.is_file())
    assert not any(path.is_symlink() for path in folder.rglob("*"))


def test_a_fetched_file_that_has_changed_does_not_get_into_the_box(
    fetched: Path, tmp_path: Path
) -> None:
    (fetched / WHEEL.stored_name).write_bytes(b"something else")

    with pytest.raises(PackageError, match=r"a 1\.0 does not have the hash"):
        prepare_folder([WHEEL], ["uv.lock"], fetched, tmp_path / "folder")


def test_a_package_that_was_not_fetched_is_named(fetched: Path, tmp_path: Path) -> None:
    (fetched / WHEEL.stored_name).unlink()

    with pytest.raises(PackageError, match=r"a 1\.0 was not fetched"):
        prepare_folder([WHEEL], ["uv.lock"], fetched, tmp_path / "folder")


@pytest.mark.parametrize("kind", ["link", "pipe", "directory"])
def test_only_a_file_is_taken_from_what_was_fetched(
    fetched: Path, tmp_path: Path, kind: str
) -> None:
    package = fetched / WHEEL.stored_name
    package.unlink()
    if kind == "link":
        # What it names has the right hash, so only the link itself is wrong.
        (tmp_path / "secret").write_bytes(CONTENT)
        package.symlink_to(tmp_path / "secret")
    elif kind == "pipe":
        os.mkfifo(package)
    else:
        package.mkdir()

    with pytest.raises(PackageError, match=r"the fetched a 1\.0 "):
        prepare_folder([WHEEL], ["uv.lock"], fetched, tmp_path / "folder")


def test_a_fetched_file_that_is_too_large_is_not_copied(
    fetched: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(package_folder, "MAX_BYTES", len(CONTENT) - 1)

    with pytest.raises(PackageError, match="too large"):
        prepare_folder([WHEEL], ["uv.lock"], fetched, tmp_path / "folder")


def test_a_stopped_run_prepares_no_more_packages(fetched: Path, tmp_path: Path) -> None:
    stopped = threading.Event()
    stopped.set()

    with pytest.raises(SandboxGoneError):
        prepare_folder([WHEEL], ["uv.lock"], fetched, tmp_path / "folder", stopped)


def test_what_was_fetched_besides_stays_out(fetched: Path, tmp_path: Path) -> None:
    (fetched / "sha256-of-something").write_bytes(b"x")

    prepare_folder([WHEEL], ["uv.lock"], fetched, tmp_path / "folder")

    assert not [p for p in tmp_path.glob("folder/**/*") if "something" in p.name]
    assert not (tmp_path / "folder/node").exists()


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        (
            b"failed\nesbuild\n0.8.57\nnpm error\n  code 1\n",
            "the package esbuild 0.8.57 could not be installed offline in the box:"
            " npm error code 1",
        ),
        (b"failed\n\n\nno space", "a package could not be installed offline in the box: no space"),
        (
            b"late\n\n\n900\n",
            "the packages could not be installed within the 900 seconds for it",
        ),
        (
            b"late\n\n\nthe agent's words",
            "the packages could not be installed within the time for it",
        ),
        (
            b"needed\nleft-pad\n\nto align.\n",
            "the agent needs the package left-pad, which the lockfiles do not name: to align."
            " To allow it, add it to the lockfile and start again",
        ),
        (
            b"missing\nleft-pad\n1.3.0\nnpm could not",
            "the agent needs the package left-pad 1.3.0, which the lockfiles do not name:"
            " npm could not. To allow it, add it to the lockfile and start again",
        ),
    ],
)
def test_a_problem_of_the_box_becomes_the_runs_message(problem: bytes, message: str) -> None:
    assert problem_message(problem) == message


@pytest.mark.parametrize("problem", [b"", b"\xff\x00\x1b[31m", b"failed", b"needed\n" * 9000])
def test_whatever_a_box_writes_makes_one_short_printable_line(problem: bytes) -> None:
    message = problem_message(problem)

    assert message.isprintable()
    assert len(message) < 2600
