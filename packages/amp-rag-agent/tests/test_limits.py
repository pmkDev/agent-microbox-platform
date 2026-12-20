"""Limits per session and per visitor at ``POST /ask`` (``amp_common.limits``).

A refused question gets ``429 rate_limit_error`` with ``retry-after``, and nothing is
retrieved or asked: the mock model's own record shows no call.
"""

import httpx
from amp_common.limits import Limit, Limiter
from amp_mock_model import Fixture
from amp_rag_agent.server import build_limiter, parser
from amp_rag_agent.testing import ServePlatform, answer_tool

QUESTION = "Which postings ask for Rust?"


def ask(url: str, session: str, visitor: str | None = None) -> httpx.Response:
    headers = {"x-amp-visitor": visitor} if visitor is not None else {}
    return httpx.post(
        f"{url}/ask",
        json={"question": QUESTION, "session": session},
        headers=headers,
        timeout=60,
    )


def reply() -> list[Fixture]:
    return [Fixture(when=QUESTION, content=answer_tool("None.", [], refused=True))]


def test_a_session_over_its_limit_gets_a_429_and_the_model_is_not_asked(
    serve_platform: ServePlatform,
) -> None:
    limiter = Limiter({"session": Limit(per_second=0.001, burst=2)})
    with serve_platform(reply(), limiter=limiter) as platform:
        first, second, third = (ask(platform.url, "chat-limit-01") for _ in range(3))
        other_session = ask(platform.url, "chat-limit-02")

    assert [first.status_code, second.status_code, third.status_code] == [200, 200, 429]
    assert third.json()["error"]["type"] == "rate_limit_error"
    assert "session" in third.json()["error"]["message"]
    assert int(third.headers["retry-after"]) >= 1
    assert other_session.status_code == 200
    assert len(platform.model_received.bodies) == 3


def test_a_visitor_over_its_limit_is_refused_across_sessions(
    serve_platform: ServePlatform,
) -> None:
    limiter = Limiter(
        {"session": Limit(per_second=100, burst=100), "visitor": Limit(per_second=0.001, burst=1)}
    )
    with serve_platform(reply(), limiter=limiter) as platform:
        first = ask(platform.url, "chat-visitor-01", visitor="visitor-a")
        refused = ask(platform.url, "chat-visitor-02", visitor="visitor-a")
        other_visitor = ask(platform.url, "chat-visitor-03", visitor="visitor-b")

    assert first.status_code == 200
    assert refused.status_code == 429
    assert "visitor" in refused.json()["error"]["message"]
    assert other_visitor.status_code == 200
    assert len(platform.model_received.bodies) == 2


def test_the_server_limits_sessions_and_visitors_by_default() -> None:
    limiter = build_limiter(
        parser().parse_args(["--pii-service", "http://pii:8080", "--token-file", "/t"])
    )

    sessions = [limiter.check({"session": "s"}) for _ in range(16)]
    visitors = [limiter.check({"visitor": "v"}) for _ in range(6)]

    assert sessions[:15] == [None] * 15
    assert sessions[15] is not None
    assert sessions[15].dimension == "session"
    assert visitors[:5] == [None] * 5
    assert visitors[5] is not None


def test_the_server_takes_its_limits_from_the_command_line() -> None:
    args = parser().parse_args(
        [
            "--pii-service",
            "http://pii:8080",
            "--token-file",
            "/t",
            "--limit-session",
            "1:1",
            "--limit-visitor",
            "1:2",
        ]
    )
    limiter = build_limiter(args)

    assert limiter.check({"session": "s"}) is None
    assert limiter.check({"session": "s"}) is not None
    assert limiter.check({"visitor": "v"}) is None
    assert limiter.check({"visitor": "v"}) is None
    assert limiter.check({"visitor": "v"}) is not None
