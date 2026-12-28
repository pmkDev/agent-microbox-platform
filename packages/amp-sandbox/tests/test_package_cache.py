"""The package cache (T1): what it takes over from a fetch, and what it drops."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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


def test_it_replaces_an_entry_that_was_changed(fetched: Path, directory: Path) -> None:
    file = put(fetched, b"content")
    cache = PackageCache(directory)
    cache.keep(fetched)
    (directory / file.name).write_bytes(b"CONTENT")

    cache.keep(fetched)

    assert (directory / file.name).read_bytes() == b"content"


def test_what_no_run_used_for_the_longest_time_makes_room(tmp_path: Path, directory: Path) -> None:
    cache = PackageCache(directory, max_bytes=30)
    first, second, third, fourth = (bytes([letter]) * 10 for letter in b"abcd")

    def run(number: int, *contents: bytes) -> None:
        fetched = tmp_path / str(number)
        fetched.mkdir()
        for content in contents:
            put(fetched, content)
        cache.keep(fetched)

    run(1, first, second, third)
    for age, content in enumerate((third, second, first)):
        os.utime(directory / name_of(content), (age, age))
    run(2, third)  # used again, so no longer the oldest
    run(3, fourth, b"larger than the whole cache may be")

    assert names(directory) == {name_of(content) for content in (first, third, fourth)}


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
