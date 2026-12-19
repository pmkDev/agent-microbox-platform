"""POST /v1/messages/count_tokens agrees with the usage of the message it counts."""

import httpx

MODEL = "claude-haiku-5-5"


def test_count_tokens_counts_the_messages(client: httpx.Client) -> None:
    request = {"model": MODEL, "messages": [{"role": "user", "content": "Count these four words."}]}

    response = client.post("/v1/messages/count_tokens", json=request)

    assert response.status_code == 200
    # "Count", "these", "four", "words", "."
    assert response.json() == {"input_tokens": 5}


def test_the_system_prompt_counts_too(client: httpx.Client) -> None:
    request = {
        "model": MODEL,
        "system": [{"type": "text", "text": "Be brief."}],
        "messages": [{"role": "user", "content": "Count these four words."}],
    }

    assert client.post("/v1/messages/count_tokens", json=request).json() == {"input_tokens": 8}


def test_the_count_matches_the_usage_of_the_message(client: httpx.Client) -> None:
    request = {
        "model": MODEL,
        "system": "You are a scripted model.",
        "messages": [{"role": "user", "content": "Describe yourself in one sentence."}],
    }

    counted = client.post("/v1/messages/count_tokens", json=request).json()
    message = client.post("/v1/messages", json={**request, "max_tokens": 64}).json()

    assert counted["input_tokens"] == message["usage"]["input_tokens"]
