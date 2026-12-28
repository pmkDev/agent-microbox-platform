"""The package cache (T1): what it takes over from a fetch, and what it drops."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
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

    def run(number: int, *contents: bytes) -> None:
        fetched = tmp_path / str(number)
        fetched.mkdir()
        for content in contents:
            put(fetched, content)
        cache.keep(fetched)
        for content in contents:
            entry = directory / name_of(content)
            if entry.exists():
                os.utime(entry, (number, number))

    first, second, third, fourth = (bytes([letter]) * 10 for letter in b"abcd")
    run(1, first)
    run(2, second, third)
    run(3, first)
    run(4, fourth, b"larger than the whole cache may be")

    left = names(directory)
    assert {name_of(first), name_of(fourth)} <= left
    assert len(left) == 3
    assert sum(path.stat().st_size for path in directory.iterdir()) <= 30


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
