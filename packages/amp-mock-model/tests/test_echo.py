"""The echo reply: what scenario (c), the PII round trip, runs against.

A message that starts with ``Echo: `` comes back as its text, and once more base64-encoded.
A hop that re-identifies pseudonyms in the answer cannot touch the encoded copy, so a
caller behind it can read exactly what the model received.
"""

import base64
from typing import Any

import httpx
from amp_mock_model import DEFAULT_TEXT, ECHO_PREFIX, create_app, echo_reply, serve

HEADERS = {"anthropic-version": "2023-06-01"}


def ask(content: Any, **extra: Any) -> dict[str, Any]:
    return {
        "model": "claude-haiku-5-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def received(text: str) -> str:
    """The text the model received, decoded from the echo's last line."""
    encoded = text.rsplit("\n", 1)[-1].removeprefix("Received (base64): ")
    return base64.b64decode(encoded, validate=True).decode()


def test_an_echo_request_comes_back_with_what_the_model_received_encoded() -> None:
    with serve(create_app(reply=echo_reply)) as url:
        answer = httpx.post(
            f"{url}/v1/messages", headers=HEADERS, json=ask("Echo: Hello [[PERSON_k7m2qx]].")
        )

    text = answer.json()["content"][0]["text"]
    assert text.startswith("Hello [[PERSON_k7m2qx]].\n")
    assert received(text) == "Hello [[PERSON_k7m2qx]]."


def test_the_echo_reads_text_blocks_and_streams_like_any_reply() -> None:
    content = [{"type": "text", "text": f"{ECHO_PREFIX}a b"}]
    with serve(create_app(reply=echo_reply)) as url:
        answer = httpx.post(f"{url}/v1/messages", headers=HEADERS, json=ask(content, stream=True))

    assert answer.headers["content-type"].startswith("text/event-stream")
    assert '"text_delta","text":"a "' in answer.text


def test_other_messages_get_the_default_reply_and_fixtures_still_win() -> None:
    with serve(create_app(reply=echo_reply)) as url:
        other = httpx.post(f"{url}/v1/messages", headers=HEADERS, json=ask("Hi there."))
        scripted = httpx.post(f"{url}/v1/messages", headers=HEADERS, json=ask("Say hello."))

    assert other.json()["content"] == [{"type": "text", "text": DEFAULT_TEXT}]
    assert scripted.json()["content"] == [{"type": "text", "text": "Hello from the mock model."}]
