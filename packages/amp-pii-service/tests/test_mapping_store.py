"""The mapping store contract, for the in-memory store and the Redis store.

The Redis store runs against fakeredis in T1 (no Redis server needed); it uses only
commands fakeredis implements (hashes, EXPIRE, WATCH/MULTI).
"""

import asyncio
import time
from collections.abc import Callable

import fakeredis
import pytest
from amp_pii_service import mapping
from amp_pii_service.mapping import InMemoryMappingStore, MappingStore, RedisMappingStore
from amp_pii_service.pseudonyms import PATTERN

MakeStore = Callable[[int], MappingStore]


def in_memory(ttl: int) -> MappingStore:
    return InMemoryMappingStore(ttl_seconds=ttl)


def redis(ttl: int) -> MappingStore:
    return RedisMappingStore(fakeredis.FakeAsyncRedis(decode_responses=True), ttl_seconds=ttl)


@pytest.fixture(params=[in_memory, redis], ids=["in-memory", "redis"])
def make_store(request: pytest.FixtureRequest) -> MakeStore:
    return request.param


def test_a_value_keeps_its_pseudonym_and_values_get_distinct_ones(make_store: MakeStore) -> None:
    store = make_store(60)

    async def scenario() -> None:
        first = await store.pseudonymize(
            "s", {"Jonas Weber": "PERSON", "a@example.com": "EMAIL_ADDRESS"}
        )
        second = await store.pseudonymize("s", {"Jonas Weber": "PERSON", "Anna Becker": "PERSON"})

        assert set(second) == {"Jonas Weber", "a@example.com", "Anna Becker"}
        assert second["Jonas Weber"] == first["Jonas Weber"]
        assert len(set(second.values())) == 3
        assert all(PATTERN.fullmatch(p) for p in second.values())
        assert second["a@example.com"].startswith("[[EMAIL_ADDRESS_")
        assert await store.reidentify("s", [second["Anna Becker"], "[[PERSON_zzzzzz]]"]) == {
            second["Anna Becker"]: "Anna Becker"
        }

    asyncio.run(scenario())


def test_sessions_do_not_share_pseudonyms(make_store: MakeStore) -> None:
    store = make_store(60)

    async def scenario() -> None:
        a = await store.pseudonymize("a", {"Jonas Weber": "PERSON"})
        b = await store.pseudonymize("b", {"Jonas Weber": "PERSON"})

        assert a["Jonas Weber"] != b["Jonas Weber"]
        assert await store.reidentify("b", [a["Jonas Weber"]]) == {}

    asyncio.run(scenario())


def test_concurrent_requests_of_a_session_agree_on_a_pseudonym(make_store: MakeStore) -> None:
    store = make_store(60)

    async def scenario() -> None:
        results = await asyncio.gather(
            *(
                store.pseudonymize("s", {"Jonas Weber": "PERSON", f"v{n}": "PERSON"})
                for n in range(20)
            )
        )
        assert len({result["Jonas Weber"] for result in results}) == 1
        final = await store.pseudonymize("s", {})
        assert len(final) == 21
        assert len(set(final.values())) == 21

    asyncio.run(scenario())


def test_the_mapping_expires_after_the_ttl_without_use(make_store: MakeStore) -> None:
    store = make_store(1)

    async def scenario() -> None:
        first = await store.pseudonymize("s", {"Jonas Weber": "PERSON"})
        await asyncio.sleep(1.2)
        assert await store.reidentify("s", [first["Jonas Weber"]]) == {}
        assert await store.pseudonymize("s", {}) == {}

    asyncio.run(scenario())


def test_every_use_renews_the_ttl(make_store: MakeStore) -> None:
    store = make_store(1)

    async def scenario() -> None:
        first = await store.pseudonymize("s", {"Jonas Weber": "PERSON"})
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            await asyncio.sleep(0.4)
            assert await store.reidentify("s", [first["Jonas Weber"]]) == {
                first["Jonas Weber"]: "Jonas Weber"
            }

    asyncio.run(scenario())


def test_a_session_has_room_for_so_many_values(
    make_store: MakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store is everybody's: who fills it stops every model call."""
    monkeypatch.setattr(mapping, "MAX_SESSION_BYTES", 10_000, raising=False)
    store = make_store(60)

    async def scenario() -> None:
        known = await store.pseudonymize("s", {"Jonas Weber": "PERSON"})
        with pytest.raises(mapping.MappingFullError):
            await store.pseudonymize("s", {f"person {n}": "PERSON" for n in range(100)})
        # Nothing of it was kept, and what was there still works.
        assert await store.pseudonymize("s", {"Jonas Weber": "PERSON"}) == known
        assert len(await store.pseudonymize("s", {"Anna Becker": "PERSON"})) == 2
        await store.pseudonymize("another", {f"person {n}": "PERSON" for n in range(20)})

    asyncio.run(scenario())
