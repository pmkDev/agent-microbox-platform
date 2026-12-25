"""The pseudonym mapping: per session, value <-> pseudonym, expiring with a TTL.

The mapping never leaves the PII service: it is never logged, never returned, and is
only used to replace values with pseudonyms in requests and pseudonyms with values in
responses. Its TTL is sliding: every use of a session renews it, and a session that is
idle for the TTL is forgotten as a whole.

A session has room for :data:`MAX_SESSION_BYTES`: the store is everybody's, and an agent can
make up as many values as it likes. A request that needs more is refused.

Sessions are opaque strings (see :func:`amp_pii_service.app.session_key`); they are
hashed before they become Redis keys.
"""

import hashlib
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from redis.asyncio import Redis
from redis.exceptions import WatchError

from amp_pii_service.pseudonyms import new_pseudonym

Clock = Callable[[], float]
#: What the values of one session may take in the store, as :func:`_check_room` counts it:
#: some 50,000 addresses or names.
MAX_SESSION_BYTES = 16 * 1024 * 1024
#: What Redis takes for a value and its pseudonym in both directions, besides their text.
_VALUE_OVERHEAD = 200


class MappingFullError(Exception):
    """The session has no room for more values."""


def _check_room(forward: Mapping[str, str]) -> None:
    """Raises :class:`MappingFullError` if a session may not have all of ``forward``."""
    size = sum(
        2 * (len(value.encode("utf-8", "surrogatepass")) + len(pseudonym)) + _VALUE_OVERHEAD
        for value, pseudonym in forward.items()
    )
    if size > MAX_SESSION_BYTES:
        raise MappingFullError("the session holds too many different personal values")


def _new_pseudonyms(
    values: Mapping[str, str], forward: Mapping[str, str], reverse: Mapping[str, str]
) -> dict[str, str]:
    """Pseudonyms for those of ``values`` (value -> entity type) a session does not know."""
    new: dict[str, str] = {}
    taken: set[str] = set()
    for value, entity_type in values.items():
        if value in forward:
            continue
        pseudonym = new_pseudonym(entity_type)
        while pseudonym in reverse or pseudonym in taken:
            pseudonym = new_pseudonym(entity_type)
        new[value] = pseudonym
        taken.add(pseudonym)
    if new:
        _check_room({**forward, **new})
    return new


class MappingStore(Protocol):
    """Where the pseudonym mapping lives."""

    async def pseudonymize(self, session: str, values: Mapping[str, str]) -> dict[str, str]:
        """Give every value (value -> entity type) a pseudonym, keeping existing ones.

        Returns the session's whole forward mapping (value -> pseudonym), including
        values from earlier requests, so the caller can replace those too. Raises
        :class:`MappingFullError`, and then keeps none of the new ones.
        """
        ...

    async def reidentify(self, session: str, pseudonyms: Iterable[str]) -> dict[str, str]:
        """The values behind those of ``pseudonyms`` the session knows (pseudonym -> value)."""
        ...


@dataclass
class _Session:
    forward: dict[str, str] = field(default_factory=lambda: {})
    reverse: dict[str, str] = field(default_factory=lambda: {})
    expires_at: float = 0.0


class InMemoryMappingStore:
    """The mapping in process memory: for T1 tests and single-replica development."""

    def __init__(self, ttl_seconds: float, clock: Clock = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()

    def _session(self, session: str) -> _Session:
        now = self._clock()
        for name in [n for n, s in self._sessions.items() if s.expires_at <= now]:
            del self._sessions[name]
        entry = self._sessions.setdefault(session, _Session())
        entry.expires_at = now + self._ttl
        return entry

    async def pseudonymize(self, session: str, values: Mapping[str, str]) -> dict[str, str]:
        with self._lock:
            entry = self._session(session)
            new = _new_pseudonyms(values, entry.forward, entry.reverse)
            entry.forward.update(new)
            entry.reverse.update({pseudonym: value for value, pseudonym in new.items()})
            return dict(entry.forward)

    async def reidentify(self, session: str, pseudonyms: Iterable[str]) -> dict[str, str]:
        with self._lock:
            entry = self._session(session)
            return {p: entry.reverse[p] for p in pseudonyms if p in entry.reverse}


class RedisMappingStore:
    """The mapping in Redis, inside the PII service's network boundary.

    A session is two hashes, ``amp:pii:<digest>:fwd`` (value -> pseudonym) and
    ``amp:pii:<digest>:rev`` (pseudonym -> value), where ``digest`` is a SHA-256 of the
    session. Both get the TTL on every use. New pseudonyms are written in a WATCH/MULTI
    transaction, so concurrent requests of one session never give one value two
    pseudonyms or one pseudonym two values. ``redis`` must decode responses
    (``decode_responses=True``).
    """

    def __init__(self, redis: Redis, ttl_seconds: int, prefix: str = "amp:pii:") -> None:
        self._redis = redis
        self._ttl = ttl_seconds
        self._prefix = prefix

    def _keys(self, session: str) -> tuple[str, str]:
        digest = hashlib.sha256(session.encode()).hexdigest()
        return f"{self._prefix}{digest}:fwd", f"{self._prefix}{digest}:rev"

    async def pseudonymize(self, session: str, values: Mapping[str, str]) -> dict[str, str]:
        forward_key, reverse_key = self._keys(session)
        async with self._redis.pipeline(transaction=True) as pipe:
            while True:
                try:
                    await pipe.watch(forward_key, reverse_key)
                    # The client decodes responses, so hashes come back as str.
                    forward = cast(dict[str, str], await pipe.hgetall(forward_key))
                    reverse_known = cast(dict[str, str], await pipe.hgetall(reverse_key))
                    new = _new_pseudonyms(values, forward, reverse_known)
                    pipe.multi()
                    if new:
                        reverse: Mapping[Any, Any] = {p: v for v, p in new.items()}
                        pipe.hset(forward_key, mapping=cast(Mapping[Any, Any], new))
                        pipe.hset(reverse_key, mapping=reverse)
                    pipe.expire(forward_key, self._ttl)
                    pipe.expire(reverse_key, self._ttl)
                    await pipe.execute()
                    return {**forward, **new}
                except WatchError:
                    continue

    async def reidentify(self, session: str, pseudonyms: Iterable[str]) -> dict[str, str]:
        forward_key, reverse_key = self._keys(session)
        wanted = sorted(set(pseudonyms))
        async with self._redis.pipeline(transaction=True) as pipe:
            if wanted:
                pipe.hmget(reverse_key, wanted)
            pipe.expire(forward_key, self._ttl)
            pipe.expire(reverse_key, self._ttl)
            results = await pipe.execute()
        if not wanted:
            return {}
        values: list[str | None] = results[0]
        return {p: v for p, v in zip(wanted, values, strict=True) if v is not None}
