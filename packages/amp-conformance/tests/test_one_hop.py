"""The suite passes a faithful hop and fails a hop that changes what it forwards."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager

import pytest
from amp_conformance import CORE_CASES, Case, ConformanceSuite, HopChain, check_case, mock_upstream

Hop = Callable[..., AbstractContextManager[str]]

CASES = {case.name: case for case in CORE_CASES}


@pytest.fixture(scope="module")
def upstream() -> Iterator[str]:
    with mock_upstream() as url:
        yield url


class TestFaithfulHop(ConformanceSuite):
    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, hop: Hop, upstream: str) -> Iterator[HopChain]:
        with hop(upstream) as entry:
            yield HopChain(name="faithful proxy", entry_url=entry, upstream_url=upstream)


def failing_cases(chain: HopChain) -> set[str]:
    failed: set[str] = set()
    for case in CORE_CASES:
        try:
            check_case(chain, case)
        except AssertionError:
            failed.add(case.name)
    return failed


def test_the_core_cases_cover_the_seam() -> None:
    assert set(CASES) >= {
        "plain-text",
        "multi-turn",
        "system-prompt",
        "tool-use-round-trip",
        "streaming-text",
        "streaming-tool-use",
        "count-tokens",
        "error-invalid-request",
        "error-authentication",
        "error-permission",
        "error-not-found",
        "error-rate-limit",
        "error-api",
        "error-overloaded",
        "error-overloaded-streaming",
    }


def test_a_hop_that_rewrites_text_fails_the_text_cases(hop: Hop, upstream: str) -> None:
    def rewrite(body: bytes) -> bytes:
        return body.replace(b"mock", b"m0ck").replace(b"box", b"b0x")

    with hop(upstream, rewrite_body=rewrite) as entry:
        failed = failing_cases(HopChain(entry_url=entry, upstream_url=upstream))

    assert {"plain-text", "streaming-text"} <= failed
    assert "count-tokens" not in failed


def test_a_hop_that_drops_retry_after_fails_the_rate_limit_case(hop: Hop, upstream: str) -> None:
    with hop(upstream, drop_response_headers=("retry-after",)) as entry:
        failed = failing_cases(HopChain(entry_url=entry, upstream_url=upstream))

    assert failed == {"error-rate-limit", "error-overloaded", "error-overloaded-streaming"}


def test_a_hop_that_ends_streams_early_fails_the_streaming_cases(hop: Hop, upstream: str) -> None:
    def cut_message_stop(body: bytes) -> bytes:
        return body.replace(b'event: message_stop\ndata: {"type":"message_stop"}\n\n', b"")

    with hop(upstream, rewrite_body=cut_message_stop) as entry:
        failed = failing_cases(HopChain(entry_url=entry, upstream_url=upstream))

    assert failed == {"streaming-text", "streaming-tool-use"}


def test_a_hop_that_rewrites_error_statuses_fails_the_error_cases(hop: Hop, upstream: str) -> None:
    with hop(upstream, status=502) as entry:
        failed = failing_cases(HopChain(entry_url=entry, upstream_url=upstream))

    assert {name for name in CASES if name.startswith("error-")} <= failed


def test_a_hop_that_drops_the_api_version_fails_every_case(hop: Hop, upstream: str) -> None:
    with hop(upstream, drop_request_headers=("anthropic-version",)) as entry:
        failed = failing_cases(HopChain(entry_url=entry, upstream_url=upstream))

    # Errors the upstream scripts never reach it, so only the version error comes back.
    assert failed == set(CASES)


def test_a_case_that_does_not_get_its_expected_outcome_fails_even_directly(
    upstream: str,
) -> None:
    case = Case(
        name="expects-a-tool-call",
        body={
            "model": "claude-haiku-5-5",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "Say hello."}],
        },
        expect_stop_reason="tool_use",
    )

    with pytest.raises(AssertionError, match="stop_reason"):
        check_case(HopChain(entry_url=upstream, upstream_url=upstream), case)
