"""The package cache (T1): what it takes over from a fetch, and what it drops."""

import errno
import hashlib
import itertools
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO

import pytest
from amp_sandbox import package_cache
from amp_sandbox.package_cache import PackageCache


@pytest.fixture
def fetched(tmp_path: Path) -> Path:
    directory = tmp_path / "fetched"
    directory.mkdir()
    return directory


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "cache"


def name_of(content: bytes, algorithm: str = "sha256") -> str:
    return f"{algorithm}-{hashlib.new(algorithm, content).hexdigest()}"


def put(directory: Path, content: bytes, algorithm: str = "sha256") -> Path:
    file = directory / name_of(content, algorithm)
    file.write_bytes(content)
    return file


def names(directory: Path) -> set[str]:
    return {path.name for path in directory.iterdir()}


def test_it_keeps_its_own_copy_of_every_package(fetched: Path, directory: Path) -> None:
    files = [put(fetched, b"content", algorithm) for algorithm in ("sha256", "sha384", "sha512")]

    PackageCache(directory).keep(fetched)

    assert names(directory) == {file.name for file in files}
    for file in files:
        entry = directory / file.name
        assert entry.stat().st_ino != file.stat().st_ino
        # The fetch's pod reads it through its group, and nobody else may.
        assert entry.stat().st_mode & 0o777 == 0o640


def test_it_takes_nothing_that_is_not_what_its_name_says(
    fetched: Path, directory: Path, tmp_path: Path
) -> None:
    good = put(fetched, b"good")
    (fetched / name_of(b"named")).write_bytes(b"another")
    (fetched / "partial").write_bytes(b"half")
    (fetched / f"{name_of(b'x')}.txt").write_bytes(b"x")
    (fetched / name_of(b"directory")).mkdir()
    # The right content behind each, so only what they are can be the reason.
    outside = tmp_path / "outside"
    outside.write_bytes(b"link")
    (fetched / name_of(b"link")).symlink_to(outside)
    os.mkfifo(fetched / name_of(b"fifo"))

    PackageCache(directory).keep(fetched)

    assert names(directory) == {good.name}


def test_what_a_fetch_left_there_leaves_no_file_open(
    fetched: Path, directory: Path, tmp_path: Path
) -> None:
    # The service lives long: what stays open adds up over the runs until it can open nothing.
    for number in range(20):
        (fetched / name_of(b"directory %d" % number)).mkdir()
    os.mkfifo(fetched / name_of(b"fifo"))
    (fetched / name_of(b"link")).symlink_to(tmp_path)
    before = set(os.listdir("/proc/self/fd"))

    PackageCache(directory).keep(fetched)

    assert set(os.listdir("/proc/self/fd")) == before


def test_a_copy_that_differs_from_what_was_checked_is_not_kept(
    fetched: Path, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(fetched, b"content")

    def copy_something_else(_source: IO[bytes], copy: IO[bytes]) -> None:
        copy.write(b"CONTENT")

    monkeypatch.setattr(shutil, "copyfileobj", copy_something_else)

    PackageCache(directory).keep(fetched)

    assert names(directory) == set()


def test_it_replaces_an_entry_that_was_changed(fetched: Path, directory: Path) -> None:
    file = put(fetched, b"content")
    cache = PackageCache(directory)
    cache.keep(fetched)
    (directory / file.name).write_bytes(b"CONTENT")

    cache.keep(fetched)

    assert (directory / file.name).read_bytes() == b"content"


@pytest.mark.parametrize("order", list(itertools.permutations([b"a" * 10, b"b" * 10, b"c" * 10])))
def test_what_no_run_used_for_the_longest_time_makes_room(
    tmp_path: Path, directory: Path, order: tuple[bytes, ...]
) -> None:
    cache = PackageCache(directory, max_bytes=30)

    def run(name: str, *contents: bytes) -> None:
        fetched = tmp_path / name
        fetched.mkdir()
        for content in contents:
            put(fetched, content)
        cache.keep(fetched)

    run("first", *order)
    for age, content in enumerate(order):
        os.utime(directory / name_of(content), (age, age))
    oldest, second, youngest = order
    new = b"d" * 10
    # The oldest is used again, so it is no longer the one to go.
    run("second", oldest, new, b"larger than the whole cache may be")

    assert names(directory) == {name_of(content) for content in (oldest, youngest, new)}, second


def test_a_small_file_with_the_name_of_a_large_entry_does_not_count_as_its_use(
    tmp_path: Path, fetched: Path, directory: Path
) -> None:
    before = tmp_path / "before"
    before.mkdir()
    entry = directory / put(before, b"large" * 1000).name
    cache = PackageCache(directory)
    cache.keep(before)
    os.utime(entry, (1, 1))
    (fetched / entry.name).write_bytes(b"x")

    cache.keep(fetched)

    assert entry.stat().st_mtime == 1


def test_a_fetch_that_was_taken_over_costs_little_time_and_pushes_nothing_out(
    tmp_path: Path, fetched: Path, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = tmp_path / "before"
    before.mkdir()
    kept = put(before, b"kept")
    cache = PackageCache(directory, max_bytes=1000)
    cache.keep(before)
    # As large as the cache, without taking space where they are.
    for number in range(100):
        with (fetched / name_of(bytes([number]))).open("wb") as sparse:
            sparse.truncate(1000)
    read: list[str] = []
    check = package_cache._has_the_hash_of_its_name  # pyright: ignore[reportPrivateUsage]

    def counting(path: Path, name: str) -> bool:
        if path.parent == fetched:
            read.append(name)
        return check(path, name)

    monkeypatch.setattr(package_cache, "_has_the_hash_of_its_name", counting)
    monkeypatch.setattr(package_cache, "MAX_BYTES", 5000)
    monkeypatch.setattr(package_cache, "MAX_PACKAGES", 50)

    cache.keep(fetched)

    assert len(read) == 5
    assert names(directory) == {kept.name}


def test_what_cannot_be_written_counts_towards_the_limit(
    fetched: Path, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(20):
        put(fetched, bytes([number]) * 100)
    tried: list[object] = []

    def disk_full(source: object, target: object) -> None:
        tried.append(target)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfileobj", disk_full)
    monkeypatch.setattr(package_cache, "MAX_BYTES", 500)

    PackageCache(directory).keep(fetched)

    assert len(tried) == 5
    assert names(directory) == set()


def test_many_small_packages_are_bounded_too(
    tmp_path: Path, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(package_cache, "MAX_PACKAGES", 4)
    monkeypatch.setattr(package_cache, "MAX_ENTRIES", 6)
    cache = PackageCache(directory)
    for number, (packages, entries) in enumerate([(5, 4), (4, 6), (4, 6)]):
        fetched = tmp_path / str(number)
        fetched.mkdir()
        for package in range(packages):
            put(fetched, bytes([number, package]))

        cache.keep(fetched)

        assert len(names(directory)) == entries


def test_runs_that_end_at_the_same_time_share_it(tmp_path: Path, directory: Path) -> None:
    contents = [bytes([number]) * 100_000 for number in range(20)]
    cache = PackageCache(directory)

    def run(number: int) -> None:
        fetched = tmp_path / str(number)
        fetched.mkdir()
        for content in contents[number : number + 10]:
            put(fetched, content)
        cache.keep(fetched)

    with ThreadPoolExecutor(8) as threads:
        list(threads.map(run, range(11)))

    assert names(directory) == {name_of(content) for content in contents}


def test_what_a_killed_service_left_half_written_is_removed(fetched: Path, directory: Path) -> None:
    directory.mkdir()
    (directory / "partial-0123456789abcdef").write_bytes(b"half")

    PackageCache(directory).keep(fetched)

    assert names(directory) == set()


def test_a_cache_that_cannot_be_used_is_said_and_ends_no_run(
    fetched: Path, directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    put(fetched, b"content")
    directory.write_text("not a directory")

    PackageCache(directory).keep(fetched)
    PackageCache(directory).keep(fetched / "missing")

    assert "the package cache cannot be used" in caplog.text
