"""Who may call the PII service, how often, and what it logs and counts."""

import io
import json
from typing import Any

import httpx
import pytest
from amp_common.limits import Limit, Limiter
from amp_common.logs import JsonLogger
from amp_pii_service.testing import (
    FORWARDER_TOKEN,
    RAG_AGENT_TOKEN,
    Recorder,
    ServePii,
    forwarder_headers,
    rag_agent_headers,
)
from prometheus_client import CollectorRegistry

MODEL = "claude-haiku-5-5"


def ask(text: str) -> dict[str, Any]:
    return {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": text}]}


def post(url: str, headers: dict[str, str], body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=url, headers=headers, timeout=30) as client:
        return client.post("/v1/messages", json=body)


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Bearer dummy-unknown-token-0000", f"Basic {FORWARDER_TOKEN}"],
    ids=["no-header", "empty", "no-token", "unknown-token", "wrong-scheme"],
)
def test_unauthenticated_callers_are_refused_and_nothing_is_forwarded(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii, authorization: str | None
) -> None:
    upstream, received = echo_upstream
    headers = forwarder_headers("run-1")
    del headers["authorization"]
    if authorization is not None:
        headers["authorization"] = authorization
    with serve_pii(upstream) as pii:
        answer = post(pii, headers, ask("Say hello."))
        counted = httpx.post(f"{pii}/v1/messages/count_tokens", headers=headers, json=ask("Hi"))

    assert answer.status_code == 401
    assert answer.json()["error"]["type"] == "authentication_error"
    assert counted.status_code == 401
    assert received.bodies == []


@pytest.mark.parametrize(
    "headers",
    [
        # A forwarder names its run with X-Run-Id, not with a chat session.
        {"authorization": f"Bearer {FORWARDER_TOKEN}", "x-amp-session": "chat-1"},
        # The RAG agent names a chat session, not a run.
        {"authorization": f"Bearer {RAG_AGENT_TOKEN}", "x-run-id": "run-1"},
        {"authorization": f"Bearer {FORWARDER_TOKEN}", "x-run-id": "run 1; DROP"},
        {"authorization": f"Bearer {FORWARDER_TOKEN}", "x-run-id": "r" * 129},
    ],
    ids=["forwarder-without-run", "rag-agent-without-session", "malformed", "too-long"],
)
def test_a_call_without_a_valid_session_is_refused(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii, headers: dict[str, str]
) -> None:
    upstream, received = echo_upstream
    with serve_pii(upstream) as pii:
        answer = post(pii, {**headers, "anthropic-version": "2023-06-01"}, ask("Say hello."))

    assert answer.status_code == 400
    assert answer.json()["error"]["type"] == "invalid_request_error"
    assert received.bodies == []


def limiter(**limits: Limit) -> Limiter:
    return Limiter(limits)


def statuses(pii: str, calls: list[dict[str, str]]) -> list[int]:
    return [post(pii, headers, ask("Say hello.")).status_code for headers in calls]


def test_the_limit_per_key_holds_across_sessions(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream, limiter=limiter(key=Limit(per_second=0.01, burst=2))) as pii:
        codes = statuses(pii, [forwarder_headers(f"run-{n}") for n in range(3)])
        other_caller = statuses(pii, [rag_agent_headers("chat-1")])
        refused = post(pii, forwarder_headers("run-9"), ask("Say hello."))

    assert codes == [200, 200, 429]
    assert other_caller == [200]
    assert refused.json()["error"]["type"] == "rate_limit_error"
    assert "key" in refused.json()["error"]["message"]
    assert int(refused.headers["retry-after"]) >= 1


def test_the_limit_per_session_holds_per_session(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream, limiter=limiter(session=Limit(per_second=0.01, burst=2))) as pii:
        codes = statuses(pii, [forwarder_headers("run-1")] * 3 + [forwarder_headers("run-2")])

    assert codes == [200, 200, 429, 200]


def test_the_limit_per_visitor_holds_per_visitor_of_the_rag_agent(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream, limiter=limiter(visitor=Limit(per_second=0.01, burst=1))) as pii:
        codes = statuses(
            pii,
            [
                rag_agent_headers("chat-1", visitor="visitor-1"),
                rag_agent_headers("chat-2", visitor="visitor-1"),
                rag_agent_headers("chat-3", visitor="visitor-2"),
            ],
        )
        # A forwarder cannot name a visitor: the header is ignored, so it is not limited.
        forwarder = statuses(pii, [{**forwarder_headers("run-1"), "x-amp-visitor": "visitor-1"}])

    assert codes == [200, 429, 200]
    assert forwarder == [200]


def test_the_logs_contain_no_planted_pii_and_no_token(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    stream = io.StringIO()
    planted = ["Erika Mustermann", "erika.mustermann@example.com", "DE89 3704 0044 0532 0130 00"]
    text = "Erika Mustermann (erika.mustermann@example.com) pays from DE89 3704 0044 0532 0130 00."
    with serve_pii(upstream, logger=JsonLogger(stream, service="pii")) as pii:
        assert post(pii, forwarder_headers("run-logs"), ask(text)).status_code == 200
        assert post(pii, forwarder_headers("run-logs"), ask(f"Fail: {text}")).status_code == 400
        unauthenticated = {**forwarder_headers("run-logs"), "authorization": "Bearer nope-0000"}
        assert post(pii, unauthenticated, ask(text)).status_code == 401

    log = stream.getvalue()
    assert [value for value in planted if value in log] == []
    assert FORWARDER_TOKEN not in log
    assert "nope-0000" not in log
    lines = [json.loads(line) for line in log.splitlines()]
    assert [line["status"] for line in lines] == [200, 400, 401]
    assert lines[0]["run_id"] == "run-logs"
    assert lines[0]["detections"] == {"PERSON": 1, "EMAIL_ADDRESS": 1, "IBAN_CODE": 1}


def test_detections_are_counted_per_entity_type_and_language(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    registry = CollectorRegistry()
    with serve_pii(upstream, registry=registry) as pii:
        post(pii, forwarder_headers("run-m"), ask("Ask Jonas Weber, jonas@example.com."))
        post(pii, forwarder_headers("run-m"), ask("Bitte schick die Rechnung an Anna Becker."))
        post(pii, {**forwarder_headers("run-m"), "authorization": "Bearer nope"}, ask("Hi"))

    def count(**labels: str) -> float | None:
        return registry.get_sample_value("amp_pii_detections_total", labels)

    assert count(entity_type="PERSON", language="en") == 1
    assert count(entity_type="EMAIL_ADDRESS", language="en") == 1
    assert count(entity_type="PERSON", language="de") == 1
    assert registry.get_sample_value("amp_pii_refusals_total", {"reason": "unauthenticated"}) == 1
