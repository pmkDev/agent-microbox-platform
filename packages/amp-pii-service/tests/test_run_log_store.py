"""The run-log store contract, for the in-memory store and the Redis store.

The Redis store runs against fakeredis, and against the Redis that AMP deploys: its scripts
and its memory are Redis's own.
"""

import asyncio
import time
from collections.abc import Callable, Generator
from itertools import count
from typing import Any

import fakeredis
import pytest
from amp_pii_service import run_log_store
from amp_pii_service.run_log_store import (
    InMemoryRunLogStore,
    Line,
    Page,
    RedisRunLogStore,
    RunLogFullError,
    RunLogStore,
)
from amp_pii_service.testing.redis import client, deployed_redis, fill
from redis.asyncio import Redis

MakeStore = Callable[[int], RunLogStore]
PREFIXES = (f"test:{number}:" for number in count())


@pytest.fixture(scope="module")
def redis_url(tmp_path_factory: pytest.TempPathFactory) -> Generator[str]:
    with deployed_redis(tmp_path_factory.mktemp("redis")) as url:
        yield url


def _deployed(url: str, ttl: int = 60) -> RunLogStore:
    redis_class: Any = Redis
    redis = redis_class.from_url(url, decode_responses=True)
    return RedisRunLogStore(redis, ttl_seconds=ttl, prefix=next(PREFIXES))


@pytest.fixture(params=["in-memory", "fakeredis", "deployed"])
def make_store(request: pytest.FixtureRequest) -> MakeStore:
    if request.param == "in-memory":
        return lambda ttl: InMemoryRunLogStore(ttl_seconds=ttl)
    if request.param == "fakeredis":
        return lambda ttl: RedisRunLogStore(
            fakeredis.FakeAsyncRedis(decode_responses=True), ttl_seconds=ttl
        )
    url: str = request.getfixturevalue("redis_url")
    return lambda ttl: _deployed(url, ttl)


def lines(*texts: str) -> list[Line]:
    return [Line(text) for text in texts]


async def refusal(store: RunLogStore, run_id: str, size: int) -> str | None:
    """Why there is no room for ``size``; None if there is, and it is reserved."""
    try:
        await store.reserve(run_id, size)
    except RunLogFullError as problem:
        return problem.full
    return None


def test_entries_wait_until_they_are_acknowledged(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        assert await store.read("r", None, 0) == Page(None, 0, [], 0)
        assert await store.begin_call("r") == 1
        await store.append("r", lines("1", "2"))

        first = await store.read("r", None, 0)
        assert (first.after, first.entries, first.open_calls) == (0, ["1", "2"], 1)
        # The reader did not get that answer: it asks again.
        assert await store.read("r", None, 0) == first

        await store.append("r", lines("3"))
        await store.end_call("r")
        assert await store.read("r", first.stream, 2) == Page(first.stream, 2, ["3"], 0)
        # Nobody else's place in another stream drops anything.
        assert await store.read("r", "another", 3) == Page(first.stream, 2, ["3"], 0)
        assert await store.read("r", first.stream, 3) == Page(first.stream, 3, [], 0)
        assert await store.begin_call("r") == 2
        assert await store.begin_call("another-run") == 1

    asyncio.run(scenario())


def test_what_is_stored_is_said_and_new_once_per_run(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        new = [Line("1", "a", "new"), Line("2", "b", "new"), Line("3", "a", "new")]
        assert await store.said("r", ["a", "b"]) == [False, False]
        assert await store.append("r", new) == [True, True, False]
        assert await store.said("r", ["a", "c", "b"]) == [True, False, True]
        assert await store.said("another-run", ["a"]) == [False]
        # What is always stored was said, too.
        assert await store.append("r", [Line("4", "a"), Line("5", "c"), Line("6")]) == [True] * 3
        assert await store.append("r", [Line("7", "c", "new")]) == [False]
        assert (await store.read("r", None, 0)).entries == ["1", "2", "4", "5", "6"]

    asyncio.run(scenario())


def test_the_same_words_are_new_in_a_new_conversation(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        line = [Line("1", "a", "new-conversation")]
        assert await store.append("r", line, conversation="x") == [True]
        assert await store.append("r", line, conversation="x") == [False]
        assert await store.append("r", line, conversation="y") == [True]
        assert await store.said("r", ["x", "y", "z"]) == [True, True, False]

    asyncio.run(scenario())


def test_a_run_is_kept_while_it_is_read_and_a_forgotten_one_starts_another_stream(
    make_store: MakeStore,
) -> None:
    async def scenario() -> None:
        store = make_store(1)
        await store.begin_call("r")
        await store.append("r", lines("1"))
        first = await store.read("r", None, 0)
        for _ in range(3):
            time.sleep(0.5)
            assert (await store.read("r", first.stream, 0)).entries == ["1"]
        time.sleep(1.2)
        assert await store.read("r", first.stream, 0) == Page(None, 0, [], 0)
        # The call that was open has nothing to end, and does not bring the run back.
        await store.end_call("r")
        assert await store.read("r", first.stream, 0) == Page(None, 0, [], 0)

        await store.append("r", lines("2"))
        second = await store.read("r", first.stream, 1)
        assert second.entries == ["2"]
        assert second.stream != first.stream

    asyncio.run(scenario())


def test_a_run_waits_for_room_until_it_is_collected(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_PENDING_BYTES", 1000)

    async def scenario() -> None:
        store = make_store(60)
        assert await refusal(store, "r", 1001) == "request"
        assert await refusal(store, "r", 700) is None
        assert await refusal(store, "r", 301) == "waiting"
        assert await refusal(store, "another-run", 700) is None
        # 400 of the 700 are used, for 300 bytes that wait.
        assert await store.append("r", lines("é" * 150), reserved=400) == [True]
        assert await refusal(store, "r", 401) == "waiting"
        assert await refusal(store, "r", 400) is None
        with pytest.raises(RunLogFullError) as waiting:
            await store.begin_call("r")
        assert waiting.value.retry

        page = await store.read("r", None, 0)
        assert await refusal(store, "r", 1) == "waiting"
        await store.read("r", page.stream, 1)
        assert await store.begin_call("r") == 1
        assert await refusal(store, "r", 300) is None
        # A call gives back what it did not use.
        await store.end_call("r", unused=1000)
        assert await refusal(store, "r", 1000) is None

    asyncio.run(scenario())


def test_a_run_has_room_for_so_much_altogether(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_RUN_BYTES", 1000)

    async def scenario() -> None:
        store = make_store(60)
        # 600 bytes, and what the fingerprint takes.
        await store.append("r", [Line("x" * 600, "a")])
        page = await store.read("r", None, 0)
        await store.read("r", page.stream, 1)
        assert await refusal(store, "r", 201) == "run"
        assert await refusal(store, "r", 150) is None
        assert await refusal(store, "r", 51) == "waiting", "until that room is used or not"
        await store.append("r", lines("x" * 200), reserved=150)
        with pytest.raises(RunLogFullError) as full:
            await store.begin_call("r")
        assert not full.value.retry
        assert await store.begin_call("another-run") == 1

    asyncio.run(scenario())


def test_all_runs_have_room_for_so_much_together_until_they_are_forgotten(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_ALL_BYTES", 1000)

    async def scenario() -> None:
        store = make_store(60)
        assert await refusal(store, "a", 400) is None
        assert await refusal(store, "b", 400) is None
        # What was said counts, also when it has been fetched.
        await store.append("b", [Line("x", "f"), Line("y", "g")], reserved=400)
        page = await store.read("b", None, 0)
        await store.read("b", page.stream, 2)
        assert await refusal(store, "c", 201) == "all"
        assert await refusal(store, "c", 200) is None
        await store.forget("b")
        assert await store.read("b", page.stream, 2) == Page(None, 0, [], 0)
        assert await refusal(store, "c", 400) is None
        assert await refusal(store, "b", 1) == "all"

    asyncio.run(scenario())


def test_a_run_nobody_asks_about_gives_its_room_back(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_ALL_BYTES", 1000)

    async def scenario() -> None:
        store = make_store(1)
        assert await refusal(store, "a", 1000) is None
        assert await refusal(store, "b", 1) == "all"
        time.sleep(1.2)
        assert await refusal(store, "b", 1000) is None

    asyncio.run(scenario())


def test_a_process_recorder_s_reports_are_stored_once_and_in_order(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        assert await store.last_report("r") == 0
        assert (await store.read("r", None, 0)).recording == "none"

        assert await store.append_reports("r", ["1", "2"], after=0, last=2, ended=False)
        # The answer to that was lost, and it comes again.
        assert not await store.append_reports("r", ["1", "2"], after=0, last=2, ended=False)
        assert await store.last_report("r") == 2
        assert (await store.read("r", None, 0)).recording == "open"

        await store.append("r", lines("model"))
        # A report can be no entry.
        assert await store.append_reports("r", [], after=2, last=4, ended=True)
        page = await store.read("r", None, 0)
        assert (page.entries, page.recording) == (["1", "2", "model"], "ended")
        assert await store.last_report("r") == 4
        assert (await store.read("r", page.stream, 3)).recording == "ended"
        assert await store.last_report("another-run") == 0

    asyncio.run(scenario())


def test_a_process_recorder_s_reports_take_the_run_s_room(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_PENDING_BYTES", 1000)
    monkeypatch.setattr(run_log_store, "MAX_RUN_BYTES", 1600)

    async def refused(store: RunLogStore, size: int, after: int) -> str:
        with pytest.raises(RunLogFullError) as full:
            await store.append_reports("r", ["x" * size], after=after, last=9, ended=True)
        return full.value.full

    async def scenario() -> None:
        store = make_store(60)
        assert await store.append_reports("r", ["x" * 700], after=0, last=1, ended=False)
        assert await refused(store, 301, 1) == "waiting"
        assert await refusal(store, "r", 301) == "waiting"
        page = await store.read("r", None, 0)
        # Nothing of a refused report counts.
        assert (page.recording, await store.last_report("r")) == ("open", 1)

        await store.read("r", page.stream, 1)
        assert await store.append_reports("r", ["x" * 500], after=1, last=2, ended=False)
        assert await refused(store, 401, 2) == "run"
        monkeypatch.setattr(run_log_store, "MAX_ALL_BYTES", 600)
        assert await refused(store, 101, 2) == "all"

    asyncio.run(scenario())


def test_a_page_has_a_size_and_at_least_one_entry(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_PAGE_BYTES", 4)

    async def scenario() -> None:
        store = make_store(60)
        await store.append("r", lines("123456", "12", "12", "1"))
        first = await store.read("r", None, 0)
        assert first.entries == ["123456"]
        second = await store.read("r", first.stream, 1)
        assert second.entries == ["12", "12"]
        assert (await store.read("r", first.stream, 3)).entries == ["1"]

    asyncio.run(scenario())


def test_many_small_entries_are_read_and_dropped_in_order(make_store: MakeStore) -> None:
    async def scenario() -> None:
        store = make_store(60)
        texts = [str(number) for number in range(1000)]
        await store.append("r", lines(*texts))
        page = await store.read("r", None, 0)
        assert page.entries == texts
        assert (await store.read("r", page.stream, 777)).entries == texts[777:]
        assert (await store.read("r", page.stream, 5000)).entries == []

    asyncio.run(scenario())


def test_a_full_redis_does_all_that_frees_memory_and_stores_nothing_by_halves(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    async def scenario(url: str) -> None:
        store = _deployed(url)
        await store.begin_call("r")
        await store.reserve("r", 1000)
        await store.append("r", [Line("x" * 100, "a")] * 200)
        with client(url) as redis:
            fill(redis)

        with pytest.raises(Exception, match="maxmemory"):
            await store.append("r", [Line("y", "b")], conversation="c")
        assert await store.said("r", ["a", "b", "c"]) == [True, False, False]
        page = await store.read("r", None, 0)
        assert len(page.entries) == 200
        assert await store.read("r", page.stream, 150) == Page(
            page.stream, 150, ["x" * 100] * 50, 1
        )
        await store.end_call("r", unused=1000)
        assert (await store.read("r", page.stream, 200)).open_calls == 0
        await store.forget("r")
        assert await store.read("r", page.stream, 200) == Page(None, 0, [], 0)

    with deployed_redis(tmp_path_factory.mktemp("full")) as url:
        asyncio.run(scenario(url))


def test_what_is_counted_is_at_least_what_redis_uses(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Otherwise the runs' share of its memory would be more than half. Small entries take
    the most besides their text."""

    async def scenario(url: str) -> None:
        store = _deployed(url)
        with client(url) as redis:
            before = redis.info("memory")["used_memory"]
            batch = 5000
            for number in range(10):
                await store.append(
                    "r", [Line("x" * 100, f"{number * batch + n:064}") for n in range(batch)]
                )
            used = redis.info("memory")["used_memory"] - before
            limit = int(redis.config_get("maxmemory")["maxmemory"])
        assert used <= 10 * batch * (100 + run_log_store.ENTRY_OVERHEAD)
        assert limit >= 2 * run_log_store.MAX_ALL_BYTES

    with deployed_redis(tmp_path_factory.mktemp("counted")) as url:
        asyncio.run(scenario(url))
