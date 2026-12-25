"""The run log's source: what a run's agent and the model told each other, as it passes.

Every model call of a run goes through the PII service in every mode, and the agent cannot
write here: it reaches the service through its forwarder only, and only with Messages API
requests. So the service records each call of a run's (:class:`CallRecorder`, entries from
:mod:`amp_pii_service.conversation`), and the sandbox service collects the entries with
``POST /amp/v1/run-log`` and keeps the run log (ADR-0017). This is a buffer, not the log:

- What the collector has acknowledged is gone, and a run that nobody asks about is
  forgotten after :data:`TTL_SECONDS`.
- It fails closed: a call that cannot be recorded is not made. The request is recorded
  before it goes to the model, and a content block of the answer before its end goes to
  the agent.
- A run has room for :data:`MAX_PENDING_BYTES` that wait for the collector and
  :data:`MAX_RUN_BYTES` altogether; a further call is refused (:class:`RunLogFullError`).

Entries hold the conversation in clear text, as the agent sees it: this is the user's own
log. They never hold a request's or an answer's headers, where every credential of the
platform's is, and anything in them shaped like an Anthropic key is redacted.
"""

import hashlib
import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from amp_common.keys import ANTHROPIC_KEY_SHAPE
from amp_common.redaction import REDACTED
from redis.asyncio import Redis

from amp_pii_service.conversation import (
    Entry,
    Item,
    StreamedAnswer,
    conversation_fingerprint,
    error_entry,
    message_items,
    request_items,
)
from amp_pii_service.mapping import Clock
from amp_pii_service.traces import CallTrace

TTL_SECONDS = 3600
MAX_PENDING_BYTES = 16 * 1024 * 1024
MAX_RUN_BYTES = 64 * 1024 * 1024
#: What one read returns at most, unless a single entry is larger.
MAX_PAGE_BYTES = 4 * 1024 * 1024
_KEY = re.compile(ANTHROPIC_KEY_SHAPE)


class RunLogFullError(Exception):
    """The run's log has no room for another call. ``retry`` if collecting it makes room."""

    def __init__(self, *, retry: bool) -> None:
        super().__init__(
            "the run log waits to be collected, try again"
            if retry
            else "the run has reached the size limit of its log"
        )
        self.retry = retry


@dataclass(frozen=True)
class Page:
    """Entries of a run, after the first ``after`` of ``stream``.

    A ``stream`` is one unbroken record of a run: when the store lost what it held, the
    run's next entry starts another. None when there is no record of the run.
    """

    stream: str | None
    after: int
    entries: list[str]
    #: Model calls that have begun and not ended: more entries may come from them.
    open_calls: int


class RunLogStore(Protocol):
    """Where entries (as JSON) wait for the collector."""

    async def begin_call(self, run_id: str) -> int:
        """Count a model call of the run's, from 1. Raises :class:`RunLogFullError`."""
        ...

    async def end_call(self, run_id: str) -> None: ...

    async def unseen(self, run_id: str, fingerprints: Sequence[str]) -> list[bool]:
        """Which of ``fingerprints`` are new to the run; from now on they are not."""
        ...

    async def append(self, run_id: str, entries: Sequence[str]) -> None: ...

    async def read(self, run_id: str, stream: str | None, after: int) -> Page:
        """The entries after the first ``after`` of ``stream``, which are dropped.

        With another ``stream`` than the store's own, everything it holds."""
        ...


def _check_room(pending: int, total: int) -> None:
    if total > MAX_RUN_BYTES:
        raise RunLogFullError(retry=False)
    if pending > MAX_PENDING_BYTES:
        raise RunLogFullError(retry=True)


def _page_of(entries: Iterable[str]) -> list[str]:
    page: list[str] = []
    size = 0
    for entry in entries:
        size += len(entry.encode())
        if page and size > MAX_PAGE_BYTES:
            break
        page.append(entry)
    return page


@dataclass
class _Run:
    stream: str = field(default_factory=lambda: secrets.token_hex(8))
    base: int = 0
    entries: list[str] = field(default_factory=lambda: [])
    seen: set[str] = field(default_factory=lambda: set())
    calls: int = 0
    open_calls: int = 0
    total: int = 0
    expires_at: float = 0.0


class InMemoryRunLogStore:
    """In process memory: for T1 tests and a single replica."""

    def __init__(self, ttl_seconds: float = TTL_SECONDS, clock: Clock = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._runs: dict[str, _Run] = {}
        self._lock = threading.Lock()

    def _known(self, run_id: str) -> _Run | None:
        now = self._clock()
        for name in [n for n, run in self._runs.items() if run.expires_at <= now]:
            del self._runs[name]
        run = self._runs.get(run_id)
        if run is not None:
            run.expires_at = now + self._ttl
        return run

    def _run(self, run_id: str) -> _Run:
        run = self._known(run_id)
        if run is None:
            run = self._runs[run_id] = _Run(expires_at=self._clock() + self._ttl)
        return run

    async def begin_call(self, run_id: str) -> int:
        with self._lock:
            run = self._run(run_id)
            _check_room(sum(len(entry.encode()) for entry in run.entries), run.total)
            run.calls += 1
            run.open_calls += 1
            return run.calls

    async def end_call(self, run_id: str) -> None:
        with self._lock:
            run = self._known(run_id)
            if run is not None:
                run.open_calls = max(0, run.open_calls - 1)

    async def unseen(self, run_id: str, fingerprints: Sequence[str]) -> list[bool]:
        with self._lock:
            seen = self._run(run_id).seen
            new: list[bool] = []
            for fingerprint in fingerprints:
                new.append(fingerprint not in seen)
                seen.add(fingerprint)
            return new

    async def append(self, run_id: str, entries: Sequence[str]) -> None:
        with self._lock:
            run = self._run(run_id)
            run.entries += entries
            run.total += sum(len(entry.encode()) for entry in entries)

    async def read(self, run_id: str, stream: str | None, after: int) -> Page:
        with self._lock:
            run = self._known(run_id)
            if run is None:
                return Page(None, 0, [], 0)
            if stream == run.stream and after > run.base:
                del run.entries[: after - run.base]
                run.base = after
            return Page(run.stream, run.base, _page_of(run.entries), run.open_calls)


class RedisRunLogStore:
    """In the PII service's Redis, next to the pseudonym mapping.

    A run is three keys, ``amp:run-log:<digest>:meta`` (a hash), ``:entries`` (a list) and
    ``:seen`` (a set), where ``digest`` is a SHA-256 of the run id. All get the TTL on every
    use. One collector reads a run, so only it removes entries. ``redis`` must decode
    responses (``decode_responses=True``).
    """

    def __init__(
        self, redis: Redis, ttl_seconds: int = TTL_SECONDS, prefix: str = "amp:run-log:"
    ) -> None:
        # redis-py types a pipeline's commands as awaitables of the synchronous results.
        self._redis: Any = redis
        self._ttl = ttl_seconds
        self._prefix = prefix

    def _keys(self, run_id: str) -> tuple[str, str, str]:
        digest = hashlib.sha256(run_id.encode()).hexdigest()
        return tuple(f"{self._prefix}{digest}:{part}" for part in ("meta", "entries", "seen"))  # type: ignore[return-value]

    def _renew(self, pipe: Any, run_id: str) -> None:
        for key in self._keys(run_id):
            pipe.expire(key, self._ttl)

    async def begin_call(self, run_id: str) -> int:
        meta, _, _ = self._keys(run_id)
        pending, total = await self._redis.hmget(meta, ["pending", "total"])
        _check_room(int(pending or 0), int(total or 0))
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hsetnx(meta, "stream", secrets.token_hex(8))
            pipe.hincrby(meta, "calls", 1)
            pipe.hincrby(meta, "open", 1)
            self._renew(pipe, run_id)
            return int((await pipe.execute())[1])

    async def end_call(self, run_id: str) -> None:
        meta, _, _ = self._keys(run_id)
        # Not for a run the store has lost: it would come back with a call too few.
        if await self._redis.hexists(meta, "stream"):
            await self._redis.hincrby(meta, "open", -1)

    async def unseen(self, run_id: str, fingerprints: Sequence[str]) -> list[bool]:
        _, _, seen = self._keys(run_id)
        async with self._redis.pipeline(transaction=True) as pipe:
            for fingerprint in fingerprints:
                pipe.sadd(seen, fingerprint)
            self._renew(pipe, run_id)
            added = await pipe.execute()
        return [bool(count) for count in added[: len(fingerprints)]]

    async def append(self, run_id: str, entries: Sequence[str]) -> None:
        meta, waiting, _ = self._keys(run_id)
        size = sum(len(entry.encode()) for entry in entries)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hsetnx(meta, "stream", secrets.token_hex(8))
            pipe.rpush(waiting, *entries)
            pipe.hincrby(meta, "pending", size)
            pipe.hincrby(meta, "total", size)
            self._renew(pipe, run_id)
            await pipe.execute()

    async def read(self, run_id: str, stream: str | None, after: int) -> Page:
        meta, waiting, _ = self._keys(run_id)
        own, base = await self._redis.hmget(meta, ["stream", "base"])
        if own is None:
            return Page(None, 0, [], 0)
        base = int(base or 0)
        if stream == own and after > base:
            done = await self._redis.lrange(waiting, 0, after - base - 1)
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.ltrim(waiting, len(done), -1)
                pipe.hincrby(meta, "base", len(done))
                pipe.hincrby(meta, "pending", -sum(len(entry.encode()) for entry in done))
                await pipe.execute()
            base += len(done)
        async with self._redis.pipeline(transaction=True) as pipe:
            # Before the entries: a call that is not open here has no entry after them.
            pipe.hget(meta, "open")
            pipe.lrange(waiting, 0, -1)
            self._renew(pipe, run_id)
            open_calls, entries, *_ = await pipe.execute()
        return Page(own, base, _page_of(entries), max(0, int(open_calls or 0)))


class CallRecorder:
    """Records one model call of a run's. :meth:`end` it, whatever happened to it."""

    def __init__(
        self,
        store: RunLogStore,
        run_id: str,
        model_call: int,
        on_end: Callable[[CallTrace], None] | None = None,
    ) -> None:
        self._store = store
        self._run_id = run_id
        self._model_call = model_call
        self._streamed = StreamedAnswer()
        self._raw = StreamedAnswer()
        #: The call as the model saw it, for its trace: ``on_end`` gets it.
        self._trace = CallTrace()
        self._on_end = on_end

    async def request(self, body: dict[str, Any], pseudonymized: dict[str, Any]) -> None:
        """Record what the request says that the run's earlier calls did not."""
        items = request_items(body)
        whole, *new = await self._store.unseen(
            self._run_id,
            [conversation_fingerprint(items), *(item.fingerprint for item in items)],
        )
        # The latest turn is new input even if it says what was said before, unless the
        # whole request is the same: then it is a retry.
        recorded = [
            index for index, item in enumerate(items) if new[index] or (item.latest and whole)
        ]
        await self._append([items[index].entry for index in recorded])
        # Pseudonymizing changes texts and never adds or removes a block.
        told = request_items(pseudonymized)
        self._trace.input = [told[index].entry for index in recorded]

    async def message(self, body: dict[str, Any], raw: dict[str, Any]) -> None:
        """Record an answer that is one JSON message: as the agent gets it, and ``raw``."""
        await self._answered(message_items(body))
        self._trace.output += _entries(message_items(raw))
        self._trace.model = raw.get("model")
        usage = raw.get("usage")
        self._trace.usage = cast(dict[str, object], usage) if isinstance(usage, dict) else {}

    async def events(self, text: str) -> None:
        """Record what these server-sent events complete, as the agent gets them."""
        await self._answered(self._streamed.feed(text))

    def raw_line(self, line: str) -> None:
        """Take in a line of the answer's events as the model sent it, for the trace."""
        self._trace.output += _entries(self._raw.feed(line + "\n"))

    async def error(self, status: int, body: object, raw: object = None) -> None:
        """Record that the call got an error instead of a message."""
        await self._append([error_entry(status, body)])
        self._trace.output.append(error_entry(status, body if raw is None else raw))

    async def end(self) -> None:
        self._trace.output += _entries(self._raw.cut_off())
        if self._raw.model is not None:
            self._trace.model, self._trace.usage = self._raw.model, self._raw.usage
        try:
            await self._answered(self._streamed.cut_off())
        finally:
            await self._store.end_call(self._run_id)
            if self._on_end is not None:
                self._on_end(self._trace)

    async def _answered(self, items: Sequence[Item | Entry]) -> None:
        said = [item.fingerprint for item in items if isinstance(item, Item)]
        if said:
            # The agent sends these back with its next call.
            await self._store.unseen(self._run_id, said)
        await self._append(_entries(items))

    async def _append(self, entries: Sequence[Entry]) -> None:
        if not entries:
            return
        ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        lines = [
            json.dumps(
                {"ts": ts, "model_call": self._model_call, **entry},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for entry in entries
        ]
        await self._store.append(self._run_id, [_storable(line) for line in lines])


def _entries(items: Iterable[Item | Entry]) -> list[Entry]:
    return [item.entry if isinstance(item, Item) else item for item in items]


def _storable(text: str) -> str:
    """``text`` without anything shaped like an Anthropic key, and as valid Unicode."""
    return _KEY.sub(REDACTED, text).encode("utf-8", "surrogatepass").decode("utf-8", "replace")
