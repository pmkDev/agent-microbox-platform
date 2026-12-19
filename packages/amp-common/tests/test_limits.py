"""Limits per key, per session and per visitor, at the public interface of amp_common.limits."""

import pytest
from amp_common.limits import Limit, Limiter, Refusal


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def test_a_burst_is_allowed_then_the_next_request_is_refused_with_a_retry_time(
    clock: FakeClock,
) -> None:
    limiter = Limiter({"key": Limit(per_second=0.5, burst=3)}, clock=clock)

    assert [limiter.check({"key": "a"}) for _ in range(3)] == [None, None, None]
    refusal = limiter.check({"key": "a"})

    assert refusal == Refusal(dimension="key", retry_after_seconds=2.0)


def test_the_bucket_refills_with_time(clock: FakeClock) -> None:
    limiter = Limiter({"session": Limit(per_second=1, burst=1)}, clock=clock)
    assert limiter.check({"session": "s"}) is None
    assert limiter.check({"session": "s"}) is not None

    clock.now += 1.0

    assert limiter.check({"session": "s"}) is None


def test_keys_of_one_dimension_have_separate_buckets(clock: FakeClock) -> None:
    limiter = Limiter({"visitor": Limit(per_second=0.1, burst=1)}, clock=clock)

    assert limiter.check({"visitor": "v1"}) is None
    assert limiter.check({"visitor": "v2"}) is None
    assert limiter.check({"visitor": "v1"}) is not None


def test_each_dimension_is_enforced_and_named_in_the_refusal(clock: FakeClock) -> None:
    limiter = Limiter(
        {
            "key": Limit(per_second=0.01, burst=100),
            "session": Limit(per_second=0.01, burst=2),
            "visitor": Limit(per_second=0.01, burst=1),
        },
        clock=clock,
    )

    assert limiter.check({"key": "k", "session": "s1", "visitor": "v1"}) is None
    refused_visitor = limiter.check({"key": "k", "session": "s1", "visitor": "v1"})
    assert refused_visitor is not None
    assert refused_visitor.dimension == "visitor"

    assert limiter.check({"key": "k", "session": "s1", "visitor": "v2"}) is None
    refused_session = limiter.check({"key": "k", "session": "s1", "visitor": "v3"})
    assert refused_session is not None
    assert refused_session.dimension == "session"


def test_a_refused_request_costs_nothing_in_the_other_dimensions(clock: FakeClock) -> None:
    limiter = Limiter(
        {"key": Limit(per_second=0.01, burst=2), "session": Limit(per_second=0.01, burst=1)},
        clock=clock,
    )

    assert limiter.check({"key": "k", "session": "s1"}) is None
    assert limiter.check({"key": "k", "session": "s1"}) is not None  # session refuses
    # The refused request did not take the key's second token.
    assert limiter.check({"key": "k", "session": "s2"}) is None


def test_a_dimension_without_a_key_is_not_limited(clock: FakeClock) -> None:
    limiter = Limiter({"visitor": Limit(per_second=0.01, burst=1)}, clock=clock)

    assert [limiter.check({"visitor": None}) for _ in range(5)] == [None] * 5
    assert [limiter.check({}) for _ in range(5)] == [None] * 5


def test_idle_buckets_are_forgotten_so_memory_stays_bounded(clock: FakeClock) -> None:
    limiter = Limiter({"visitor": Limit(per_second=1, burst=1)}, clock=clock, max_keys=10)

    for index in range(1000):
        assert limiter.check({"visitor": f"v{index}"}) is None
        clock.now += 1.0

    assert limiter.tracked_keys() <= 10


def test_a_limit_must_allow_something() -> None:
    with pytest.raises(ValueError, match="burst"):
        Limit(per_second=1, burst=0)
    with pytest.raises(ValueError, match="per_second"):
        Limit(per_second=0, burst=1)
