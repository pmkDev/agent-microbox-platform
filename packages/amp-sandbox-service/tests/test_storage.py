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


def test_folders_and_objects_are_listed_apart(store: ObjectStore) -> None:
    store.put("runs/r1/patch.diff", b"x")
    store.put("runs/r2/deep/er", b"x")
    store.put("runs/loose", b"x")

    assert store.folders("runs") == {"r1", "r2"}
    assert store.objects("runs") == {"loose"}
    assert store.objects("runs/r1") == {"patch.diff"}
    assert store.folders("none") == store.objects("runs/none") == frozenset()


def test_a_deleted_object_is_gone_but_not_for_who_reads_it(store: ObjectStore) -> None:
    store.put("runs/r1/log.jsonl", b"one\ntwo\n")
    store.put("top", b"x")
    with store.open("runs/r1/log.jsonl") as log:
        assert log.read(4) == b"one\n"
        store.delete("runs/r1/log.jsonl")
        store.delete("top")
        assert log.read() == b"two\n"

    store.delete("runs/r1/log.jsonl")
    store.delete("runs/none/log.jsonl")
    with pytest.raises(KeyError):
        store.get("runs/r1/log.jsonl")
    with pytest.raises(KeyError):
        store.open("runs/r1/log.jsonl")
    with pytest.raises(KeyError):
        store.read("runs/r1/log.jsonl", 0, 1)
    assert store.objects("runs/r1") == frozenset()


def test_what_a_killed_service_was_writing_is_deleted_in_that_folder_alone(tmp_path: Path) -> None:
    (tmp_path / "runs/r1/deep").mkdir(parents=True)
    (tmp_path / "runs/r2").mkdir()
    store = FilesystemObjectStore(tmp_path)
    store.put("runs/r1/patch.diff", b"x")
    for folder in ("runs/r1", "runs/r1/deep", "runs/r2"):
        (tmp_path / folder / ".partial-abcd1234").write_text("half")

    store.delete_unfinished("runs/r1")
    store.delete_unfinished("runs/none")

    assert store.objects("runs/r1") == {"patch.diff"}
    assert store.objects("runs/r1/deep") == store.objects("runs/r2") == {".partial-abcd1234"}


@pytest.mark.parametrize("key", ["../escape", "/abs/path", "runs/../../x", "", "."])
def test_nothing_outside_the_store_is_listed_or_deleted(store: ObjectStore, key: str) -> None:
    for operation in (store.folders, store.objects, store.delete, store.delete_unfinished):
        with pytest.raises(ValueError, match="key"):
            operation(key)


def test_a_link_is_neither_listed_nor_deleted_nor_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "patch.diff").write_text("x")
    store = FilesystemObjectStore(tmp_path / "store")
    store.put("runs/r1/other", b"x")
    (tmp_path / "store/runs/r2").symlink_to(outside)
    (tmp_path / "store/runs/r1/patch.diff").symlink_to(outside / "patch.diff")

    assert store.folders("runs") == {"r1"}
    assert store.objects("runs/r1") == {"other"}
    store.delete("runs/r2/patch.diff")
    store.delete("runs/r1/patch.diff")

    assert (outside / "patch.diff").exists()
    assert (tmp_path / "store/runs/r1/patch.diff").is_symlink()
