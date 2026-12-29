"""Deleting a directory of the hand-over storage (T1). What a package fetch leaves there can be
anything: its pod parses what the internet sends, and may have been taken over."""

import errno
import os
import resource
import tracemalloc
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from amp_sandbox.workspace import remove_directory

#: As long as a name may be, nearly: the path of a file in there is far longer than PATH_MAX.
NAME = "d" * 250


def nest(directory: Path, levels: int) -> None:
    """Directories inside each other, with a file in the innermost."""
    directory.mkdir(parents=True, exist_ok=True)
    here = os.open(directory, os.O_RDONLY)
    for _ in range(levels):
        os.mkdir(NAME, dir_fd=here)
        inner = os.open(NAME, os.O_RDONLY, dir_fd=here)
        os.close(here)
        here = inner
    os.close(os.open("file", os.O_WRONLY | os.O_CREAT, dir_fd=here))
    os.close(here)


@contextmanager
def open_files_limited_to(limit: int) -> Generator[None]:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_deep_directories_take_only_a_few_open_files(tmp_path: Path) -> None:
    nest(tmp_path / "left", 200)
    # The limit is on the number of a new descriptor, so it starts at the highest one in use.
    highest = max(int(number) for number in os.listdir("/proc/self/fd"))

    with open_files_limited_to(highest + 30):
        remove_directory(tmp_path / "left")

    assert list(tmp_path.iterdir()) == []


def test_deep_directories_take_no_more_memory_than_flat_ones(tmp_path: Path) -> None:
    # The sandbox service may have 512 MiB. Python's own rmtree takes 125 MiB for these.
    nest(tmp_path / "left", 1000)

    with open_files_limited_to(min(4096, resource.getrlimit(resource.RLIMIT_NOFILE)[1])):
        tracemalloc.start()
        try:
            remove_directory(tmp_path / "left")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert list(tmp_path.iterdir()) == []
    assert peak < 1024 * 1024


def test_a_directory_with_very_many_names_is_deleted(tmp_path: Path) -> None:
    for number in range(2500):
        (tmp_path / "left" / "inner" / f"{number}" / "deep").mkdir(parents=True)
        (tmp_path / "left" / "inner" / f"file-{number}").touch()

    remove_directory(tmp_path / "left")

    assert list(tmp_path.iterdir()) == []


def test_a_full_disk_does_not_keep_deep_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for branch in range(5):
        nest(tmp_path / "left" / f"{branch}", 30)
    rename, refused = os.rename, list[str]()

    def rename_with_little_room(source: str, target: str, **where: int) -> None:
        # The directories that are deleted meanwhile make room.
        if len(refused) < 3:
            refused.append(source)
            raise OSError(errno.ENOSPC, "No space left on device")
        rename(source, target, **where)

    monkeypatch.setattr(os, "rename", rename_with_little_room)

    remove_directory(tmp_path / "left")

    assert refused
    assert list(tmp_path.iterdir()) == []


def test_it_ends_with_the_reason_when_nothing_can_be_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nest(tmp_path / "left", 30)

    def no_room(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "rename", no_room)

    with pytest.raises(OSError, match="No space left"):
        remove_directory(tmp_path / "left")


def test_everything_in_it_is_deleted_and_nothing_outside(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_bytes(b"kept")
    left = tmp_path / "left"
    for place in ("a/same/x", "b/same/x", "a/b/c/x"):
        (left / place).mkdir(parents=True)
        (left / place / "file").write_bytes(b"file")
        (left / place / "to-a-directory").symlink_to(outside)
        (left / place / "to-a-file").symlink_to(outside / "kept")
        os.mkfifo(left / place / "fifo")
    (left / "link").symlink_to(outside)

    remove_directory(left)

    assert [path.name for path in tmp_path.iterdir()] == ["outside"]
    assert (outside / "kept").read_bytes() == b"kept"


def test_a_link_in_its_place_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_bytes(b"kept")
    (tmp_path / "link").symlink_to(outside)

    with pytest.raises(NotADirectoryError):
        remove_directory(tmp_path / "link")

    assert (outside / "kept").read_bytes() == b"kept"


def test_a_link_that_takes_the_place_of_a_directory_meanwhile_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_bytes(b"kept")
    (tmp_path / "left" / "inner" / "deep").mkdir(parents=True)
    rmdir = os.rmdir

    def replace_after_rmdir(path: Path | str, *, dir_fd: int | None = None) -> None:
        try:
            rmdir(path, dir_fd=dir_fd)
        finally:
            if path == "inner":
                (tmp_path / "left" / "inner").rename(tmp_path / "moved")
                (tmp_path / "left" / "inner").symlink_to(outside)

    monkeypatch.setattr(os, "rmdir", replace_after_rmdir)

    with pytest.raises(NotADirectoryError):
        remove_directory(tmp_path / "left")

    assert (outside / "kept").read_bytes() == b"kept"


def test_what_somebody_else_deletes_meanwhile_is_no_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = tmp_path / "left"
    (left / "inner" / "deep").mkdir(parents=True)
    (left / "file").touch()
    rmdir, unlink = os.rmdir, os.unlink

    def rmdir_and_lose_it(path: Path | str, *, dir_fd: int | None = None) -> None:
        try:
            rmdir(path, dir_fd=dir_fd)
        except OSError:
            if path == "inner":
                rmdir(left / "inner" / "deep")
                rmdir(left / "inner")
            raise

    def lose_it_and_unlink(path: str, *, dir_fd: int) -> None:
        unlink(path, dir_fd=dir_fd)
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", rmdir_and_lose_it)
    monkeypatch.setattr(os, "unlink", lose_it_and_unlink)

    remove_directory(left)

    assert list(tmp_path.iterdir()) == []


def test_a_directory_that_is_gone_is_no_error(tmp_path: Path) -> None:
    remove_directory(tmp_path / "gone")
