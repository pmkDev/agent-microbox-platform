"""The ObjectStore interface, for every implementation."""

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
