"""The run-log store contract, for the in-memory store and the Redis store.

The Redis store runs against fakeredis in T1, as the mapping store does.
"""

import asyncio
import time
from collections.abc import Callable

import fakeredis
import pytest
from amp_pii_service import run_log
from amp_pii_service.run_log import (
    InMemoryRunLogStore,
    Page,
    RedisRunLogStore,
    RunLogFullError,
    RunLogStore,
)

MakeStore = Callable[[int], RunLogStore]


def in_memory(ttl: int) -> RunLogStore:
    return InMemoryRunLogStore(ttl_seconds=ttl)


def redis(ttl: int) -> RunLogStore:
    return RedisRunLogStore(fakeredis.FakeAsyncRedis(decode_responses=True), ttl_seconds=ttl)


@pytest.fixture(params=[in_memory, redis], ids=["in-memory", "redis"])
def make_store(request: pytest.FixtureRequest) -> MakeStore:
    return request.param


def test_entries_wait_until_they_are_acknowledged(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        assert await store.read("r", None, 0) == Page(None, 0, [], 0)
        assert await store.begin_call("r") == 1
        await store.append("r", ["1", "2"])

        first = await store.read("r", None, 0)
        assert (first.after, first.entries, first.open_calls) == (0, ["1", "2"], 1)
        # The reader did not get that answer: it asks again.
        assert await store.read("r", None, 0) == first

        await store.append("r", ["3"])
        await store.end_call("r")
        assert await store.read("r", first.stream, 2) == Page(first.stream, 2, ["3"], 0)
        # Nobody else's place in another stream drops anything.
        assert await store.read("r", "another", 3) == Page(first.stream, 2, ["3"], 0)
        assert await store.read("r", first.stream, 3) == Page(first.stream, 3, [], 0)
        assert await store.begin_call("r") == 2
        assert await store.begin_call("another-run") == 1

    asyncio.run(scenario())


def test_a_fingerprint_is_new_once_per_run(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        assert await store.unseen("r", ["a", "b", "a"]) == [True, True, False]
        assert await store.unseen("r", ["b", "c"]) == [False, True]
        assert await store.unseen("another-run", ["a"]) == [True]

    asyncio.run(scenario())


def test_a_run_is_kept_while_it_is_read_and_a_forgotten_one_starts_another_stream(
    make_store: MakeStore,
) -> None:
    async def scenario() -> None:
        store = make_store(1)
        await store.begin_call("r")
        await store.append("r", ["1"])
        first = await store.read("r", None, 0)
        for _ in range(3):
            time.sleep(0.5)
            assert (await store.read("r", first.stream, 0)).entries == ["1"]
        time.sleep(1.2)
        assert await store.read("r", first.stream, 0) == Page(None, 0, [], 0)
        # The call that was open has nothing to end, and does not bring the run back.
        await store.end_call("r")
        assert await store.read("r", first.stream, 0) == Page(None, 0, [], 0)

        await store.append("r", ["2"])
        second = await store.read("r", first.stream, 1)
        assert second.entries == ["2"]
        assert second.stream != first.stream

    asyncio.run(scenario())


def test_a_run_without_room_gets_no_further_call(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log, "MAX_PENDING_BYTES", 10)
    monkeypatch.setattr(run_log, "MAX_RUN_BYTES", 20)

    async def scenario() -> None:
        store = make_store(60)
        await store.append("r", ["é" * 6])
        with pytest.raises(RunLogFullError) as waiting:
            await store.begin_call("r")
        assert waiting.value.retry
        page = await store.read("r", None, 0)
        await store.read("r", page.stream, 1)
        assert await store.begin_call("r") == 1

        await store.append("r", ["x" * 9])
        with pytest.raises(RunLogFullError) as full:
            await store.begin_call("r")
        assert not full.value.retry
        assert await store.begin_call("another-run") == 1

    asyncio.run(scenario())


def test_a_page_has_a_size_and_at_least_one_entry(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log, "MAX_PAGE_BYTES", 4)

    async def scenario() -> None:
        store = make_store(60)
        await store.append("r", ["123456", "12", "12", "1"])
        first = await store.read("r", None, 0)
        assert first.entries == ["123456"]
        second = await store.read("r", first.stream, 1)
        assert second.entries == ["12", "12"]
        assert (await store.read("r", first.stream, 3)).entries == ["1"]

    asyncio.run(scenario())
