"""``POST /amp/v1/pseudonymize``: the RAG agent's texts for its traces, in pseudonymized form.

The RAG agent never sees what the model saw: the PII service pseudonymizes on the way in
and re-identifies on the way out. Its traces must hold only the pseudonymized form, so
it asks the PII service for it, in the same session as the model call, and gets the same
pseudonyms the model saw plus counts per entity type.
"""

import httpx
import pytest
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.testing import Recorder, ServePii, forwarder_headers, rag_agent_headers

PATH = "/amp/v1/pseudonymize"
PLANTED = ("Erika Mustermann", "erika.mustermann@example.com", "+49 30 12345678")


def test_texts_come_back_pseudonymized_with_counts_per_entity_type(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    texts = [
        "Please write to Erika Mustermann at erika.mustermann@example.com.",
        "Call +49 30 12345678 after lunch.",
        "Nothing personal here.",
    ]
    with serve_pii(upstream) as url:
        answer = httpx.post(
            url + PATH, headers=rag_agent_headers("chat-0001"), json={"texts": texts}
        )

    assert answer.status_code == 200
    body = answer.json()
    assert len(body["texts"]) == 3
    assert body["texts"][2] == "Nothing personal here."
    for value in PLANTED:
        assert value not in answer.text
    assert body["counts"] == {"PERSON": 1, "EMAIL_ADDRESS": 1, "PHONE_NUMBER": 1}
    assert [m.group(1) for m in PATTERN.finditer(body["texts"][0])] == [
        "PERSON",
        "EMAIL_ADDRESS",
    ]
    assert received.bodies == []  # nothing goes to the upstream


def test_the_pseudonyms_are_those_the_model_saw_in_the_same_session(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    question = "Is Erika Mustermann the contact for this job?"
    with serve_pii(upstream) as url:
        headers = rag_agent_headers("chat-0002")
        httpx.post(
            url + "/v1/messages",
            headers=headers,
            json={
                "model": "claude-haiku-5-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": question}],
            },
        )
        traced = httpx.post(url + PATH, headers=headers, json={"texts": [question]}).json()
        other = httpx.post(
            url + PATH, headers=rag_agent_headers("chat-0003"), json={"texts": [question]}
        ).json()

    seen_by_model = received.bodies[0]["messages"][0]["content"]
    assert traced["texts"] == [seen_by_model]
    assert other["texts"] != [seen_by_model]


def test_forwarders_may_not_use_it(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream) as url:
        answer = httpx.post(url + PATH, headers=forwarder_headers("run-0001"), json={"texts": []})

    assert answer.status_code == 403
    assert answer.json()["error"]["type"] == "permission_error"


def test_unauthenticated_callers_are_refused(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream) as url:
        answer = httpx.post(url + PATH, json={"texts": ["Erika Mustermann"]})

    assert answer.status_code == 401
    assert "Erika" not in answer.text


@pytest.mark.parametrize(
    "body",
    [{}, {"texts": "one"}, {"texts": [1]}, {"texts": ["x"] * 65}, [], {"texts": ["x" * 100_001]}],
    ids=["no-texts", "not-a-list", "not-strings", "too-many", "not-an-object", "too-long"],
)
def test_malformed_bodies_are_refused(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii, body: object
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream) as url:
        answer = httpx.post(url + PATH, headers=rag_agent_headers("chat-0004"), json=body)

    assert answer.status_code == 400
    assert answer.json()["error"]["type"] == "invalid_request_error"
