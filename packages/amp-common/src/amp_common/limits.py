"""Token-bucket limits per key, per session and per visitor, for every AMP service.

A :class:`Limiter` holds one :class:`Limit` per dimension (for example ``key``,
``session`` and ``visitor``) and a bucket per key of each dimension. A request names its
key in each dimension; it passes only if every named bucket has a token, and then takes
one from each. A refused request takes nothing. The buckets live in process memory, so a
limit holds per replica.
"""

import argparse
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass

Clock = Callable[[], float]


@dataclass(frozen=True)
class Limit:
    """``burst`` requests at once, refilled at ``per_second`` requests per second."""

    per_second: float
    burst: int

    def __post_init__(self) -> None:
        if self.per_second <= 0:
            raise ValueError("per_second must be positive")
        if self.burst < 1:
            raise ValueError("burst must be at least 1")


def limit_argument(text: str) -> Limit:
    """``PER_SECOND:BURST`` (for example ``2:30``) as a :class:`Limit`: an argparse type."""
    rate, _, burst = text.partition(":")
    try:
        return Limit(per_second=float(rate), burst=int(burst))
    except ValueError as problem:
        raise argparse.ArgumentTypeError(
            f"{text!r}: expected PER_SECOND:BURST ({problem})"
        ) from None


@dataclass(frozen=True)
class Refusal:
    """The dimension whose limit was hit, and when its bucket next has a token."""

    dimension: str
    retry_after_seconds: float


@dataclass
class _Bucket:
    tokens: float
    updated: float


class Limiter:
    """Token buckets for several dimensions. Thread-safe.

    At most ``max_keys`` buckets are kept per dimension: full buckets are forgotten first
    (they are the same as a new one), then the least recently used.
    """

    def __init__(
        self,
        limits: Mapping[str, Limit],
        *,
        clock: Clock = time.monotonic,
        max_keys: int = 100_000,
    ) -> None:
        self._limits = dict(limits)
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, OrderedDict[str, _Bucket]] = {
            dimension: OrderedDict() for dimension in self._limits
        }
        self._lock = threading.Lock()

    def check(self, keys: Mapping[str, str | None]) -> Refusal | None:
        """Take a token in every dimension ``keys`` names, or refuse and take none.

        A dimension that has no limit, or whose key is None, is not limited.
        """
        with self._lock:
            now = self._clock()
            buckets: list[_Bucket] = []
            for dimension, limit in self._limits.items():
                key = keys.get(dimension)
                if key is None:
                    continue
                bucket = self._bucket(dimension, key, limit, now)
                if bucket.tokens < 1:
                    wait = (1 - bucket.tokens) / limit.per_second
                    return Refusal(dimension=dimension, retry_after_seconds=wait)
                buckets.append(bucket)
            for bucket in buckets:
                bucket.tokens -= 1
            return None

    def tracked_keys(self) -> int:
        """How many buckets are held, over all dimensions."""
        with self._lock:
            return sum(len(buckets) for buckets in self._buckets.values())

    def _bucket(self, dimension: str, key: str, limit: Limit, now: float) -> _Bucket:
        buckets = self._buckets[dimension]
        bucket = buckets.get(key)
        if bucket is None:
            if len(buckets) >= self._max_keys:
                self._forget(buckets, limit, now)
            bucket = buckets[key] = _Bucket(tokens=float(limit.burst), updated=now)
        else:
            refill = (now - bucket.updated) * limit.per_second
            bucket.tokens = min(float(limit.burst), bucket.tokens + refill)
            bucket.updated = now
            buckets.move_to_end(key)
        return bucket

    def _forget(self, buckets: "OrderedDict[str, _Bucket]", limit: Limit, now: float) -> None:
        for key in [
            key
            for key, bucket in buckets.items()
            if bucket.tokens + (now - bucket.updated) * limit.per_second >= limit.burst
        ]:
            del buckets[key]
        while len(buckets) >= self._max_keys:
            buckets.popitem(last=False)
