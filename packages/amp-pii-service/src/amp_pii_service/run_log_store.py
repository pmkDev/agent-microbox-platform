"""Where a run log's entries wait for the sandbox service, and how much room they have.

No run, and no number of them, may take the model path from the others: the entries wait in
the same Redis as the pseudonyms, without which no model call goes through. So room is
**reserved** before anything is sent to the store (:meth:`RunLogStore.reserve`), in one step
for all calls that are open, and a call that gets none is refused
(:class:`RunLogFullError`):

- a run has :data:`MAX_PENDING_BYTES` for entries that wait, and :data:`MAX_RUN_BYTES` for
  all it ever stores;
- all runs together have :data:`MAX_ALL_BYTES`, half of what Redis takes
  (``deploy/values/pii-redis.yaml``).

What only frees memory works in a full Redis too: reading, ending a call, forgetting a run.

What is stored is also remembered as said, in the same step (:meth:`RunLogStore.append`): an
entry that could not be stored is still new when the agent sends it again.
"""

import hashlib
import secrets
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from redis.asyncio import Redis

from amp_pii_service.mapping import Clock

TTL_SECONDS = 3600
MAX_PENDING_BYTES = 16 * 1024 * 1024
MAX_RUN_BYTES = 64 * 1024 * 1024
MAX_ALL_BYTES = 192 * 1024 * 1024
#: What an entry takes besides its text, most of it for its fingerprint, which stays when the
#: entry has been fetched.
ENTRY_OVERHEAD = 200
#: What one read returns at most, unless a single entry is larger.
MAX_PAGE_BYTES = 4 * 1024 * 1024

Full = Literal["request", "run", "waiting", "all"]
_FULL: dict[str, str] = {
    "request": "this is too large for the run log",
    "run": "the run has reached the size limit of its log",
    "waiting": "the run log waits to be collected, try again",
    "all": "the logs of all runs wait to be collected, try again",
}


class RunLogFullError(Exception):
    """There is no room in the log: because of the request alone, of what the run has stored
    since it began, or of what waits, the run's or everybody's."""

    def __init__(self, full: Full) -> None:
        super().__init__(_FULL[full])
        self.full: Full = full

    @property
    def retry(self) -> bool:
        """Whether collecting makes room."""
        return self.full in ("waiting", "all")


@dataclass(frozen=True)
class Line:
    """An entry as it is stored, and when it is: always, if the run has not said its
    ``fingerprint`` yet, or if this or the whole conversation is new."""

    text: str
    fingerprint: str | None = None
    when: Literal["always", "new", "new-conversation"] = "always"

    @property
    def size(self) -> int:
        """The room it needs."""
        return len(self.text.encode()) + ENTRY_OVERHEAD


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
        """Count a model call of the run's, from 1. Raises :class:`RunLogFullError` if there
        is no room for even one more entry."""
        ...

    async def end_call(self, run_id: str, unused: int = 0) -> None:
        """End a call, and give back what is ``unused`` of the room it reserved."""
        ...

    async def said(self, run_id: str, fingerprints: Sequence[str]) -> list[bool]:
        """Which of ``fingerprints`` the run has said."""
        ...

    async def reserve(self, run_id: str, size: int) -> None:
        """Set room aside for entries to come. Raises :class:`RunLogFullError`."""
        ...

    async def append(
        self,
        run_id: str,
        lines: Sequence[Line],
        *,
        reserved: int = 0,
        conversation: str | None = None,
    ) -> list[bool]:
        """Store ``lines`` and remember their fingerprints, and the ``conversation``'s, as
        said: all of it, or nothing if it raises. ``reserved`` of the room set aside is used
        up by it. Says which lines were stored."""
        ...

    async def read(self, run_id: str, stream: str | None, after: int) -> Page:
        """The entries after the first ``after`` of ``stream``, which are dropped.

        With another ``stream`` than the store's own, everything it holds."""
        ...

    async def forget(self, run_id: str) -> None:
        """Drop everything about a run that has ended."""
        ...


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
    said: set[str] = field(default_factory=lambda: set())
    calls: int = 0
    open_calls: int = 0
    pending: int = 0
    reserved: int = 0
    total: int = 0
    expires_at: float = 0.0

    @property
    def held(self) -> int:
        return self.pending + self.reserved + len(self.said) * ENTRY_OVERHEAD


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
            if run.total >= MAX_RUN_BYTES:
                raise RunLogFullError("run")
            if run.pending + run.reserved >= MAX_PENDING_BYTES:
                raise RunLogFullError("waiting")
            run.calls += 1
            run.open_calls += 1
            return run.calls

    async def end_call(self, run_id: str, unused: int = 0) -> None:
        with self._lock:
            run = self._known(run_id)
            if run is not None:
                run.open_calls = max(0, run.open_calls - 1)
                run.reserved = max(0, run.reserved - unused)

    async def said(self, run_id: str, fingerprints: Sequence[str]) -> list[bool]:
        with self._lock:
            run = self._known(run_id)
            return [run is not None and fingerprint in run.said for fingerprint in fingerprints]

    async def reserve(self, run_id: str, size: int) -> None:
        with self._lock:
            run = self._run(run_id)
            if size > MAX_PENDING_BYTES:
                raise RunLogFullError("request")
            if run.total + size > MAX_RUN_BYTES:
                raise RunLogFullError("run")
            if (
                run.pending + run.reserved + size > MAX_PENDING_BYTES
                or run.total + run.reserved + size > MAX_RUN_BYTES
            ):
                raise RunLogFullError("waiting")
            if sum(each.held for each in self._runs.values()) + size > MAX_ALL_BYTES:
                raise RunLogFullError("all")
            run.reserved += size

    async def append(
        self,
        run_id: str,
        lines: Sequence[Line],
        *,
        reserved: int = 0,
        conversation: str | None = None,
    ) -> list[bool]:
        with self._lock:
            run = self._run(run_id)
            before = len(run.said)
            new_conversation = conversation is not None and conversation not in run.said
            if conversation is not None:
                run.said.add(conversation)
            stored: list[bool] = []
            for line in lines:
                new = line.fingerprint is not None and line.fingerprint not in run.said
                if line.fingerprint is not None:
                    run.said.add(line.fingerprint)
                stored.append(
                    new
                    or line.when == "always"
                    or (line.when == "new-conversation" and new_conversation)
                )
            texts = [line.text for line, kept in zip(lines, stored, strict=True) if kept]
            size = sum(len(text.encode()) for text in texts)
            run.entries += texts
            run.pending += size
            run.total += size + (len(run.said) - before) * ENTRY_OVERHEAD
            run.reserved = max(0, run.reserved - reserved)
            return stored

    async def read(self, run_id: str, stream: str | None, after: int) -> Page:
        with self._lock:
            run = self._known(run_id)
            if run is None:
                return Page(None, 0, [], 0)
            if stream == run.stream and after > run.base:
                done = run.entries[: after - run.base]
                del run.entries[: len(done)]
                run.base += len(done)
                run.pending -= sum(len(entry.encode()) for entry in done)
            return Page(run.stream, run.base, _page_of(run.entries), run.open_calls)

    async def forget(self, run_id: str) -> None:
        with self._lock:
            self._runs.pop(run_id, None)


#: Every script gets the run's keys: meta, entries, said. In a script, one command that is
#: refused for want of memory keeps those before it: so the first write of a script that needs
#: memory is one that can be refused, and the first of one that frees some is EXPIRE, which
#: never is, and after which Redis lets a script finish.
_NUMBER = """
local function number(key, field)
  return tonumber(redis.call('HGET', key, field) or '0')
end
"""
_RENEW = """
local function renew(ttl)
  for _, key in ipairs(KEYS) do redis.call('EXPIRE', key, ttl) end
end
"""
_BEGIN = (
    _NUMBER
    + _RENEW
    + """
local ttl, stream, max_pending, max_run = ARGV[1], ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
if number(KEYS[1], 'total') >= max_run then return 'run' end
if number(KEYS[1], 'pending') + number(KEYS[1], 'reserved') >= max_pending then
  return 'waiting'
end
redis.call('HSETNX', KEYS[1], 'stream', stream)
redis.call('HINCRBY', KEYS[1], 'open', 1)
local call = redis.call('HINCRBY', KEYS[1], 'calls', 1)
renew(ttl)
return call
"""
)
_END = (
    _NUMBER
    + _RENEW
    + """
-- Not for a run the store has lost: it would come back with a call too few.
if redis.call('HEXISTS', KEYS[1], 'stream') == 0 then return end
renew(ARGV[1])
redis.call('HSET', KEYS[1], 'open', math.max(0, number(KEYS[1], 'open') - 1),
  'reserved', math.max(0, number(KEYS[1], 'reserved') - tonumber(ARGV[2])))
"""
)
#: Besides the run's keys: the set of the runs that hold room, by their digest.
_RESERVE = (
    _NUMBER
    + """
local size, overhead = tonumber(ARGV[3]), tonumber(ARGV[4])
local max_pending, max_run, max_all = tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local prefix, digest = ARGV[8], ARGV[9]
local total, reserved = number(KEYS[1], 'total'), number(KEYS[1], 'reserved')
if size > max_pending then return 'request' end
if total + size > max_run then return 'run' end
if number(KEYS[1], 'pending') + reserved + size > max_pending
    or total + reserved + size > max_run then
  return 'waiting'
end
local held, gone = 0, {}
for _, run in ipairs(redis.call('SMEMBERS', KEYS[4])) do
  local meta = prefix .. run .. ':meta'
  if redis.call('EXISTS', meta) == 1 then
    held = held + number(meta, 'pending') + number(meta, 'reserved')
      + number(meta, 'said') * overhead
  else
    gone[#gone + 1] = run
  end
end
if held + size > max_all then return 'all' end
redis.call('HSETNX', KEYS[1], 'stream', ARGV[2])
redis.call('HINCRBY', KEYS[1], 'reserved', size)
redis.call('SADD', KEYS[4], digest)
for _, run in ipairs(gone) do redis.call('SREM', KEYS[4], run) end
for index = 1, 3 do redis.call('EXPIRE', KEYS[index], ARGV[1]) end
return 'ok'
"""
)
_APPEND = (
    _NUMBER
    + _RENEW
    + """
local ttl, stream, reserved, overhead = ARGV[1], ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
local conversation = ARGV[5]
redis.call('HSETNX', KEYS[1], 'stream', stream)
local said, size, stored = 0, 0, {}
local new_conversation = false
if conversation ~= '' then
  new_conversation = redis.call('SADD', KEYS[3], conversation) == 1
  if new_conversation then said = 1 end
end
for index = 6, #ARGV, 3 do
  local fingerprint, when, text = ARGV[index], ARGV[index + 1], ARGV[index + 2]
  local new = fingerprint ~= '' and redis.call('SADD', KEYS[3], fingerprint) == 1
  if new then said = said + 1 end
  if new or when == 'always' or (when == 'new-conversation' and new_conversation) then
    redis.call('RPUSH', KEYS[2], text)
    size = size + #text
    stored[#stored + 1] = 1
  else
    stored[#stored + 1] = 0
  end
end
redis.call('HINCRBY', KEYS[1], 'pending', size)
redis.call('HINCRBY', KEYS[1], 'said', said)
redis.call('HINCRBY', KEYS[1], 'total', size + said * overhead)
redis.call('HSET', KEYS[1], 'reserved', math.max(0, number(KEYS[1], 'reserved') - reserved))
renew(ttl)
return stored
"""
)
_READ = (
    _NUMBER
    + _RENEW
    + """
local stream, after, max_page = ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
local own = redis.call('HGET', KEYS[1], 'stream')
if not own then return false end
renew(ARGV[1])
-- In steps: small entries can be a hundred thousand.
local step = 64
local base = number(KEYS[1], 'base')
if stream == own then
  while base < after do
    local done = redis.call('LRANGE', KEYS[2], 0, math.min(step, after - base) - 1)
    if #done == 0 then break end
    local freed = 0
    for _, entry in ipairs(done) do freed = freed + #entry end
    redis.call('LTRIM', KEYS[2], #done, -1)
    base = redis.call('HINCRBY', KEYS[1], 'base', #done)
    redis.call('HINCRBY', KEYS[1], 'pending', -freed)
  end
end
local page, size, full = {}, 0, false
while not full do
  local more = redis.call('LRANGE', KEYS[2], #page, #page + step - 1)
  if #more == 0 then break end
  for _, entry in ipairs(more) do
    size = size + #entry
    if #page > 0 and size > max_page then
      full = true
      break
    end
    page[#page + 1] = entry
  end
end
return {own, base, number(KEYS[1], 'open'), page}
"""
)


class RedisRunLogStore:
    """In the PII service's Redis, next to the pseudonym mapping.

    A run is three keys, ``amp:run-log:<digest>:meta`` (a hash), ``:entries`` (a list) and
    ``:said`` (a set of fingerprints), where ``digest`` is a SHA-256 of the run id. All get
    the TTL on every use. ``amp:run-log:runs`` is the set of the digests, for the room of all
    runs together. Every change is one script, so it happens whole or not at all. ``redis``
    must decode responses (``decode_responses=True``).
    """

    def __init__(
        self, redis: Redis, ttl_seconds: int = TTL_SECONDS, prefix: str = "amp:run-log:"
    ) -> None:
        # redis-py types commands as awaitables of the synchronous results.
        self._redis: Any = redis
        self._ttl = ttl_seconds
        self._prefix = prefix
        self._begin = self._redis.register_script(_BEGIN)
        self._end = self._redis.register_script(_END)
        self._reserve = self._redis.register_script(_RESERVE)
        self._append = self._redis.register_script(_APPEND)
        self._read = self._redis.register_script(_READ)

    def _digest(self, run_id: str) -> str:
        return hashlib.sha256(run_id.encode()).hexdigest()

    def _keys(self, run_id: str) -> list[str]:
        digest = self._digest(run_id)
        return [f"{self._prefix}{digest}:{part}" for part in ("meta", "entries", "said")]

    async def begin_call(self, run_id: str) -> int:
        limits = [MAX_PENDING_BYTES, MAX_RUN_BYTES]
        begun = await self._begin(
            keys=self._keys(run_id), args=[self._ttl, secrets.token_hex(8), *limits]
        )
        if isinstance(begun, str):
            raise RunLogFullError("run" if begun == "run" else "waiting")
        return int(begun)

    async def end_call(self, run_id: str, unused: int = 0) -> None:
        await self._end(keys=self._keys(run_id), args=[self._ttl, unused])

    async def said(self, run_id: str, fingerprints: Sequence[str]) -> list[bool]:
        if not fingerprints:
            return []
        found = await self._redis.smismember(self._keys(run_id)[2], list(fingerprints))
        return [bool(each) for each in found]

    async def reserve(self, run_id: str, size: int) -> None:
        limits = [MAX_PENDING_BYTES, MAX_RUN_BYTES, MAX_ALL_BYTES]
        full: Any = await self._reserve(
            keys=[*self._keys(run_id), f"{self._prefix}runs"],
            args=[
                self._ttl, secrets.token_hex(8), size, ENTRY_OVERHEAD, *limits,
                self._prefix, self._digest(run_id),
            ],
        )  # fmt: skip
        if full != "ok":
            raise RunLogFullError(full)

    async def append(
        self,
        run_id: str,
        lines: Sequence[Line],
        *,
        reserved: int = 0,
        conversation: str | None = None,
    ) -> list[bool]:
        args: list[Any] = [
            self._ttl, secrets.token_hex(8), reserved, ENTRY_OVERHEAD, conversation or "",
        ]  # fmt: skip
        for line in lines:
            args += [line.fingerprint or "", line.when, line.text]
        stored = await self._append(keys=self._keys(run_id), args=args)
        return [bool(each) for each in stored]

    async def read(self, run_id: str, stream: str | None, after: int) -> Page:
        found = await self._read(
            keys=self._keys(run_id), args=[self._ttl, stream or "", after, MAX_PAGE_BYTES]
        )
        if found is None:
            return Page(None, 0, [], 0)
        own, base, open_calls, entries = found
        return Page(own, int(base), entries, int(open_calls))

    async def forget(self, run_id: str) -> None:
        await self._redis.delete(*self._keys(run_id))
        await self._redis.srem(f"{self._prefix}runs", self._digest(run_id))
