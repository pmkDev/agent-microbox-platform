"""The ObjectStore interface, for every implementation."""

import resource
from pathlib import Path

import pytest
from amp_sandbox_service.storage import FilesystemObjectStore, InMemoryObjectStore, ObjectStore


@pytest.fixture(params=["memory", "filesystem"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> ObjectStore:
    if request.param == "memory":
        return InMemoryObjectStore()
    return FilesystemObjectStore(tmp_path / "objects")


def test_an_object_reads_back_as_written(store: ObjectStore) -> None:
    store.put("runs/r1/patch.diff", b"\x00binary\n")

    assert store.get("runs/r1/patch.diff") == b"\x00binary\n"


def test_a_missing_object_is_a_key_error(store: ObjectStore) -> None:
    with pytest.raises(KeyError):
        store.get("runs/none/events.jsonl")


@pytest.mark.parametrize("key", ["../escape", "/abs/path", "runs/../../x", "runs//x", "", "a\\b"])
def test_a_key_outside_the_store_is_refused(store: ObjectStore, key: str) -> None:
    with pytest.raises(ValueError, match="key"):
        store.put(key, b"x")


def test_an_object_grows_and_is_read_in_parts(store: ObjectStore) -> None:
    store.put("runs/r1/log.jsonl", b"one\n")
    store.append("runs/r1/log.jsonl", b"two\n")
    store.append("runs/r1/log.jsonl", b"three\n")

    assert store.read("runs/r1/log.jsonl", 4, 8) == b"two\n"
    assert store.get("runs/r1/log.jsonl") == b"one\ntwo\nthree\n"


def test_what_a_full_disk_cuts_off_does_not_stay(tmp_path: Path) -> None:
    store = FilesystemObjectStore(tmp_path)
    store.put("log.jsonl", b"one\n")
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    # A file may grow to 6 bytes: of the next 4, 2 are written before it fails.
    resource.setrlimit(resource.RLIMIT_FSIZE, (6, hard))
    try:
        with pytest.raises(OSError, match="too large"):
            store.append("log.jsonl", b"two\n")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))

    assert store.get("log.jsonl") == b"one\n"
