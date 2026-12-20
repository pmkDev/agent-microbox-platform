"""PII protection at the Messages API seam: what reaches the upstream, and what comes back.

The detector is the deployed one (Presidio with the pinned spaCy models). Planted values
are invented; what reached the upstream is read from the upstream's own record.
"""

import re
from typing import Any

import httpx
import pytest
from amp_pii_service.app import PII_DETECTIONS_HEADER
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.testing import (
    ModelPath,
    Recorder,
    ServePii,
    forwarder_headers,
    rag_agent_headers,
)

MODEL = "claude-haiku-5-5"

PLANTED_EN = {
    "Erika Mustermann": "PERSON",
    "erika.mustermann@example.com": "EMAIL_ADDRESS",
    "+49 30 12345678": "PHONE_NUMBER",
    "DE89 3704 0044 0532 0130 00": "IBAN_CODE",
    "4111 1111 1111 1111": "CREDIT_CARD",
    "203.0.113.42": "IP_ADDRESS",
    "Jonas Weber": "PERSON",
}
PLANTED_DE = {
    "Max Mustermann": "PERSON",
    "030 12345678": "PHONE_NUMBER",
    "Anna Becker": "PERSON",
    "anna.becker@firma-beispiel.example.org": "EMAIL_ADDRESS",
}


def ask(content: Any, **extra: Any) -> dict[str, Any]:
    return {
        "model": MODEL,
        "max_tokens": 256,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def planted_conversation() -> dict[str, Any]:
    """Every place a request carries text, each holding planted values."""
    return {
        "model": MODEL,
        "max_tokens": 256,
        "system": [
            {"type": "text", "text": "You help Erika Mustermann (erika.mustermann@example.com)."}
        ],
        "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "Call me on +49 30 12345678 about the invoice."},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I will read the customer file for Jonas Weber."},
                    {
                        "type": "tool_use",
                        "id": "toolu_0001",
                        "name": "read_file",
                        "input": {"path": "customers.txt", "who": ["Jonas Weber"]},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_0001",
                        "content": [
                            {
                                "type": "text",
                                "text": "Jonas Weber paid with 4111 1111 1111 1111 "
                                "from 203.0.113.42.",
                            }
                        ],
                    },
                    {
                        "type": "document",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": "Refund to DE89 3704 0044 0532 0130 00, Jonas Weber.",
                        },
                    },
                    {
                        "type": "text",
                        "text": "Mein Name ist Max Mustermann, meine Telefonnummer ist "
                        "030 12345678. Bitte schick die Rechnung an Anna Becker, "
                        "anna.becker@firma-beispiel.example.org.",
                    },
                ],
            },
        ],
    }


def post(url: str, headers: dict[str, str], body: dict[str, Any], path: str = "/v1/messages"):
    with httpx.Client(base_url=url, headers=headers, timeout=30) as client:
        return client.post(path, json=body)


def pseudonyms_in(text: str) -> list[str]:
    return [match.group(0) for match in PATTERN.finditer(text)]


def test_planted_pii_never_reaches_the_upstream(model_path: ModelPath, serve_pii: ServePii) -> None:
    before = len(model_path.received.bodies)
    with serve_pii(model_path.key_proxy_url) as pii:
        answer = post(pii, forwarder_headers("run-planted"), planted_conversation())
        counted = post(
            pii,
            forwarder_headers("run-planted"),
            {k: v for k, v in planted_conversation().items() if k != "max_tokens"},
            path="/v1/messages/count_tokens",
        )

    assert answer.status_code == 200, answer.text
    assert counted.status_code == 200, counted.text
    received = Recorder(model_path.received.bodies[before:], model_path.received.headers[before:])
    assert len(received.bodies) == 2
    leaked = [value for value in {**PLANTED_EN, **PLANTED_DE} if value in received.text()]
    assert leaked == []
    # Each planted value became a pseudonym of its entity type.
    types = {
        re.sub(r"_[a-z0-9]+\]\]$", "", p).removeprefix("[[") for p in pseudonyms_in(received.text())
    }
    assert types >= {
        "PERSON",
        "EMAIL_ADDRESS",
        "PHONE_NUMBER",
        "IBAN_CODE",
        "CREDIT_CARD",
        "IP_ADDRESS",
    }


def test_the_upstream_never_sees_the_callers_token_or_session_headers(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    with serve_pii(upstream) as pii:
        post(pii, forwarder_headers("run-headers"), ask("Say hello."))
        post(pii, rag_agent_headers("chat-1", visitor="visitor-1"), ask("Say hello."))

    for headers in received.headers:
        assert {
            "authorization",
            "x-api-key",
            "x-run-id",
            "x-amp-session",
            "x-amp-visitor",
        }.isdisjoint(headers)
        assert headers["anthropic-version"] == "2023-06-01"


def test_the_response_contains_the_original_values_again(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    said = "Please email Erika Mustermann at erika.mustermann@example.com today."
    with serve_pii(upstream) as pii:
        answer = post(pii, forwarder_headers("run-echo"), ask(said))

    assert answer.status_code == 200
    content = answer.json()["content"]
    assert content[0] == {"type": "text", "text": f"You said: {said}"}
    assert content[1]["input"] == {"note": said, "nested": {"items": [said, 7]}}
    # The upstream saw only pseudonyms, which it echoed.
    assert "Erika Mustermann" not in received.text()
    assert len(set(pseudonyms_in(received.text()))) == 2


def test_a_forwarder_learns_how_many_values_its_request_held_and_nothing_else(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    # The count of detected values, for the run's PII detection rate (a drift signal): the
    # forwarder logs it. Only forwarders get it; the RAG agent gets its counts elsewhere.
    upstream, _ = echo_upstream
    said = "Please email Erika Mustermann at erika.mustermann@example.com today."
    with serve_pii(upstream) as pii:
        planted = post(pii, forwarder_headers("run-count"), ask(said))
        clean = post(pii, forwarder_headers("run-count"), ask("Say hello."))
        failed = post(pii, forwarder_headers("run-count"), ask("Fail: write to Jonas Weber"))
        rag = post(pii, rag_agent_headers("chat-count"), ask(said))

    assert planted.headers[PII_DETECTIONS_HEADER] == "2"
    assert clean.headers[PII_DETECTIONS_HEADER] == "0"
    # The upstream answered an error, but the request reached it pseudonymized.
    assert failed.status_code == 400
    assert failed.headers[PII_DETECTIONS_HEADER] == "1"
    assert rag.status_code == 200
    assert PII_DETECTIONS_HEADER not in rag.headers


def test_a_request_that_never_reached_the_upstream_has_no_count(serve_pii: ServePii) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        answer = post(pii, forwarder_headers("run-unreachable"), ask("Write to Jonas Weber"))

    assert answer.status_code == 502
    assert PII_DETECTIONS_HEADER not in answer.headers


def test_an_upstream_error_message_is_re_identified_too(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream) as pii:
        answer = post(pii, forwarder_headers("run-error"), ask("Fail: write to Jonas Weber"))

    assert answer.status_code == 400
    assert answer.json()["error"] == {
        "type": "invalid_request_error",
        "message": "cannot do Fail: write to Jonas Weber",
    }


def sent_pseudonyms(pii: str, headers: dict[str, str], received: Recorder, text: str) -> list[str]:
    before = len(received.bodies)
    assert post(pii, headers, ask(text)).status_code == 200
    return pseudonyms_in(Recorder(received.bodies[before:]).text())


def test_the_same_value_gets_the_same_pseudonym_within_a_session(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    headers = forwarder_headers("run-stable")
    with serve_pii(upstream) as pii:
        first = sent_pseudonyms(pii, headers, received, "Ask Jonas Weber about the release.")
        second = sent_pseudonyms(
            pii, headers, received, "Did Jonas Weber reply? Tell Erika Mustermann and Jonas Weber."
        )

    assert len(first) == 1
    assert second[0] == second[2] == first[0]
    assert second[1] != first[0]


def test_the_same_value_gets_different_pseudonyms_across_sessions(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    text = "Ask Jonas Weber about the release."
    with serve_pii(upstream) as pii:
        run_a = sent_pseudonyms(pii, forwarder_headers("run-a"), received, text)
        run_b = sent_pseudonyms(pii, forwarder_headers("run-b"), received, text)
        # The RAG agent naming a session with the same id is still another session.
        chat = sent_pseudonyms(pii, rag_agent_headers("run-a"), received, text)

    assert len({*run_a, *run_b, *chat}) == 3


def test_a_pseudonym_from_another_session_is_not_re_identified(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    with serve_pii(upstream) as pii:
        [pseudonym] = sent_pseudonyms(
            pii, forwarder_headers("run-owner"), received, "Ask Jonas Weber."
        )
        answer = post(pii, forwarder_headers("run-other"), ask(f"Who is {pseudonym}?"))

    assert answer.json()["content"][0]["text"] == f"You said: Who is {pseudonym}?"


def test_a_value_the_session_knows_is_replaced_where_the_detector_misses_it(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    code = 'author = "Priya Raman"'
    with serve_pii(upstream) as pii:
        # Control: on its own, the detector does not see a name in this line of code.
        post(pii, forwarder_headers("run-control"), ask(code))
        assert "Priya Raman" in received.text()
        received.bodies.clear()

        headers = forwarder_headers("run-known")
        [pseudonym] = sent_pseudonyms(
            pii, headers, received, "Ask Priya Raman to review the pull request."
        )
        answer = post(pii, headers, ask(code))

    assert "Priya Raman" not in Recorder(received.bodies).text()
    assert pseudonyms_in(Recorder(received.bodies[-1:]).text()) == [pseudonym]
    assert answer.json()["content"][0]["text"] == f"You said: {code}"


def test_the_mapping_expires_with_the_ttl(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    now = [0.0]
    store = InMemoryMappingStore(ttl_seconds=60, clock=lambda: now[0])
    headers = forwarder_headers("run-ttl")
    text = "Ask Jonas Weber about the release."
    with serve_pii(upstream, store=store) as pii:
        [first] = sent_pseudonyms(pii, headers, received, text)
        now[0] += 59  # every use renews the TTL
        [renewed] = sent_pseudonyms(pii, headers, received, text)
        now[0] += 59
        [still] = sent_pseudonyms(pii, headers, received, text)
        now[0] += 61  # idle for longer than the TTL
        expired = post(pii, headers, ask(f"Who is {first}?"))
        [fresh] = sent_pseudonyms(pii, headers, received, text)

    assert first == renewed == still
    assert expired.json()["content"][0]["text"] == f"You said: Who is {first}?"
    assert fresh != first


IMAGE = {
    "type": "image",
    "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
}
PDF = {
    "type": "document",
    "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBE"},
}


def test_thinking_blocks_pass_unchanged(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    thinking = {"type": "thinking", "thinking": "Jonas Weber asked.", "signature": "c2ln"}
    body: dict[str, Any] = {
        "model": MODEL,
        "max_tokens": 256,
        "messages": [
            {"role": "user", "content": "What is this?"},
            {"role": "assistant", "content": [thinking, {"type": "text", "text": "A logo."}]},
            {"role": "user", "content": "Thanks."},
        ],
    }
    with serve_pii(upstream) as pii:
        assert post(pii, forwarder_headers("run-blocks"), body).status_code == 200

    assert received.bodies[-1]["messages"][1]["content"][0] == thinking


@pytest.mark.parametrize(
    "content",
    [
        [IMAGE, {"type": "text", "text": "What is this?"}],
        [PDF],
        [{"type": "tool_result", "tool_use_id": "toolu_0001", "content": [IMAGE]}],
    ],
    ids=["image", "pdf-document", "image-in-tool-result"],
)
def test_unscanned_media_is_refused_by_default_and_not_forwarded(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii, content: list[Any]
) -> None:
    upstream, received = echo_upstream
    with serve_pii(upstream) as pii:
        answer = post(pii, forwarder_headers("run-media"), ask(content))

    assert answer.status_code == 400
    assert answer.json()["type"] == "error"
    assert answer.json()["error"]["type"] == "invalid_request_error"
    assert "cannot scan" in answer.json()["error"]["message"]
    assert received.bodies == []


def test_unscanned_media_passes_unchanged_when_explicitly_allowed(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    content = [IMAGE, PDF, {"type": "text", "text": "What is this?"}]
    with serve_pii(upstream, allow_unscanned_media=True) as pii:
        assert post(pii, forwarder_headers("run-media-allowed"), ask(content)).status_code == 200

    sent = received.bodies[-1]["messages"][0]["content"]
    assert sent[0] == IMAGE
    assert sent[1] == PDF


@pytest.mark.parametrize(
    "block",
    [
        {"type": "search_result", "source": "https://example.com", "title": "t", "content": []},
    ],
    ids=["unknown-block"],
)
def test_content_the_service_cannot_scan_is_refused_and_not_forwarded(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii, block: dict[str, Any]
) -> None:
    upstream, received = echo_upstream
    with serve_pii(upstream) as pii:
        answer = post(pii, forwarder_headers("run-unsupported"), ask([block]))

    assert answer.status_code == 400
    assert answer.json()["error"]["type"] == "invalid_request_error"
    assert received.bodies == []


def test_an_unreachable_upstream_is_a_502(serve_pii: ServePii) -> None:
    with serve_pii("http://127.0.0.1:9") as pii:
        answer = post(pii, forwarder_headers("run-down"), ask("Say hello."))

    assert answer.status_code == 502
    assert answer.json()["error"]["type"] == "api_error"
