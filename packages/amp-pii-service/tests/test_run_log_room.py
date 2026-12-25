"""The run log's room: no run, and no number of them, takes the model path from the others.

The PII service runs against the Redis that AMP deploys, with its memory limit: the runs'
logs wait there next to the pseudonyms, without which no model call goes through.
"""

import json
from collections.abc import Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from amp_pii_service.mapping import RedisMappingStore
from amp_pii_service.run_log_store import RedisRunLogStore
from amp_pii_service.testing import ServePii, forwarder_headers, rag_agent_headers
from amp_pii_service.testing.redis import client, deployed_redis, fill, used_mib
from amp_pii_service.testing.run_log import MODEL, RUN, Agent, model, read, text
from redis.asyncio import Redis

MIB = 1024 * 1024
OTHER = "20261225T093005Z-ffffffffffffffff"


@pytest.fixture
def redis_url(tmp_path: Path) -> Generator[str]:
    with deployed_redis(tmp_path) as url:
        yield url


def _stores(url: str) -> dict[str, Any]:
    redis_class: Any = Redis
    redis = redis_class.from_url(url, decode_responses=True)
    return {"store": RedisMappingStore(redis, ttl_seconds=3600), "run_log": RedisRunLogStore(redis)}


def _large_call(pii: str, run: str, number: int, size: int) -> int:
    """The status of a call with new content of this size, which nobody scans."""
    thinking = {"type": "thinking", "thinking": f"{number:04}" + "x" * size, "signature": "s"}
    body = {
        "model": MODEL,
        "max_tokens": 9,
        "messages": [{"role": "user", "content": [thinking]}],
    }
    return httpx.post(
        f"{pii}/v1/messages", content=json.dumps(body), headers=forwarder_headers(run), timeout=120
    ).status_code


def _large_calls(pii: str, runs: Sequence[str], each: int, size: int) -> set[int]:
    """The statuses of ``each`` calls per run, all at once."""

    def call(number: int) -> int:
        return _large_call(pii, runs[number % len(runs)], number, size)

    calls = len(runs) * each
    with ThreadPoolExecutor(calls) as pool:
        return set(pool.map(call, range(calls)))


def _waiting(pii: str, run: str) -> int:
    """The bytes of the run's entries that wait to be fetched, all of them fetched."""
    size, stream, after = 0, None, 0
    while (page := read(pii, run, stream, after))["entries"]:
        size += sum(len(json.dumps(entry)) for entry in page["entries"])
        stream, after = page["stream"], page["after"] + len(page["entries"])
    return size


def test_a_full_redis_still_gives_its_entries_away(serve_pii: ServePii, redis_url: str) -> None:
    with (
        client(redis_url) as redis,
        model([text("One.")]) as (upstream, _),
        serve_pii(upstream, **_stores(redis_url)) as pii,
    ):
        Agent(pii).call(text("First."))
        fill(redis)

        first = read(pii)
        assert [e["text"] for e in first["entries"]] == [
            "You are a coding agent.",
            "First.",
            "One.",
        ]
        rest = read(pii, stream=first["stream"], after=3)

    assert (rest["after"], rest["entries"], rest["open_calls"]) == (3, [], 0)


def test_parallel_calls_of_two_runs_leave_the_model_path_to_the_others(
    serve_pii: ServePii, redis_url: str
) -> None:
    """Two runs, as many as the sandbox service runs at once, each with 29 large calls."""
    runs: Sequence[str] = (RUN, OTHER)
    answers = [[text("Ok.")] for _ in range(100)]
    with (
        client(redis_url) as redis,
        model(*answers) as (upstream, _),
        serve_pii(upstream, **_stores(redis_url)) as pii,
    ):
        statuses = _large_calls(pii, runs, each=29, size=7 * MIB)
        used = used_mib(redis)
        Agent(pii, run="20261225T093005Z-0000000000000001").call(text("I am Erika Mustermann."))
        asked = httpx.post(
            f"{pii}/v1/messages",
            json={
                "model": MODEL,
                "max_tokens": 9,
                "messages": [{"role": "user", "content": "I am Jonas Weber."}],
            },
            headers=rag_agent_headers("chat"),
            timeout=30,
        )
        waiting = [_waiting(pii, run) for run in runs]
        again = _large_call(pii, RUN, 99, 7 * MIB)

    assert statuses == {200, 503}
    assert asked.status_code == 200
    assert max(waiting) <= 16 * MIB
    assert used < 128, "of 384 MiB, for two runs with 16 MiB each and what is on its way"
    assert again == 200, "what was fetched makes room"
