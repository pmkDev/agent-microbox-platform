"""Programmed replies: a reply computed from the request, streamed in chosen pieces.

Hops that rewrite requests (the PII service puts pseudonyms in) cannot be tested with
fixtures, because the rewritten request matches none. A test then gives the mock a reply
function, and chooses how text and tool-call JSON are cut into deltas.
"""

import json
from typing import Any

import httpx
from amp_mock_model import DEFAULT_TEXT, Fixture, create_app, serve

HEADERS = {"anthropic-version": "2023-06-01"}
MODEL = "claude-haiku-5-5"


def said(body: dict[str, Any]) -> list[dict[str, Any]]:
    text = body["messages"][-1]["content"]
    return [
        {"type": "text", "text": f"You said: {text}"},
        {"type": "tool_use", "id": "toolu_echo_0001", "name": "note", "input": {"note": text}},
    ]


def ask(content: str, **extra: Any) -> dict[str, Any]:
    return {
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def deltas(text: str) -> list[dict[str, Any]]:
    events = [json.loads(line.removeprefix("data: ")) for line in text.split("\n")]
    return [e["delta"] for e in events if e.get("type") == "content_block_delta"]


def test_a_reply_function_answers_what_no_fixture_matches() -> None:
    with serve(create_app(reply=said)) as url:
        answer = httpx.post(f"{url}/v1/messages", headers=HEADERS, json=ask("abc"))
        scripted = httpx.post(f"{url}/v1/messages", headers=HEADERS, json=ask("Say hello."))

    assert answer.json()["content"] == said(ask("abc"))
    assert answer.json()["stop_reason"] == "tool_use"
    assert scripted.json()["content"] == [{"type": "text", "text": "Hello from the mock model."}]


def test_split_functions_choose_the_streamed_deltas() -> None:
    app = create_app(reply=said, split_text=list, split_json=lambda s: [s[:3], s[3:]])
    with serve(app) as url:
        answer = httpx.post(f"{url}/v1/messages", headers=HEADERS, json=ask("ab", stream=True))

    data = [line for line in answer.text.split("\n") if line.startswith("data: ")]
    assert deltas("\n".join(data)) == [
        *({"type": "text_delta", "text": c} for c in "You said: ab"),
        {"type": "input_json_delta", "partial_json": '{"n'},
        {"type": "input_json_delta", "partial_json": 'ote": "ab"}'},
    ]


def test_a_pseudonymized_question_gets_the_reply_scripted_for_the_clear_one() -> None:
    # The PII service may replace any word it saw as PII in the session (a town, say)
    # with a pseudonym. The mock reads each pseudonym as "some words" and matches the
    # fixture of the clear text, so its replies do not depend on what was detected.
    fixture = Fixture(
        when="What does a pilot earn in Brightwater?",
        content=[{"type": "text", "text": "The postings do not say."}],
    )
    with serve(create_app([fixture])) as url:
        replaced = httpx.post(
            f"{url}/v1/messages",
            headers=HEADERS,
            json=ask("What does a pilot earn in [[PERSON_k7m2qx]]?"),
        )
        two = httpx.post(
            f"{url}/v1/messages",
            headers=HEADERS,
            json=ask("What does a [[PERSON_k7m2qx]] earn in [[LOCATION_abcdef]]?"),
        )
        other = httpx.post(
            f"{url}/v1/messages",
            headers=HEADERS,
            json=ask("What does a pilot eat in [[X_k7m2qx]]?"),
        )

    assert replaced.json()["content"] == fixture.content
    assert two.json()["content"] == fixture.content
    assert other.json()["content"] == [{"type": "text", "text": DEFAULT_TEXT}]
