"""Error responses in Anthropic's error JSON shape."""

from typing import Any

import httpx
import pytest
from amp_mock_model import create_app, serve

MODEL = "claude-haiku-5-5"
DUMMY_KEY = "dummy-secret-0000"


def ask(content: str, **extra: Any) -> dict[str, Any]:
    return {
        "model": MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def assert_error(response: httpx.Response, status: int, error_type: str) -> None:
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == error_type
    assert isinstance(body["error"]["message"], str)
    assert body["error"]["message"]
    assert body["request_id"] == response.headers["request-id"]


def test_a_request_without_max_tokens_is_invalid(client: httpx.Client) -> None:
    request = {"model": MODEL, "messages": [{"role": "user", "content": "Say hello."}]}

    response = client.post("/v1/messages", json=request)

    assert_error(response, 400, "invalid_request_error")
    assert response.json()["error"]["message"] == "max_tokens: Field required"


@pytest.mark.parametrize(
    "request_body",
    [
        {"max_tokens": 64, "messages": [{"role": "user", "content": "Hi"}]},
        {"model": MODEL, "max_tokens": 64, "messages": []},
        {"model": MODEL, "max_tokens": 64, "messages": [{"role": "robot", "content": "Hi"}]},
        {"model": MODEL, "max_tokens": 0, "messages": [{"role": "user", "content": "Hi"}]},
    ],
    ids=["no-model", "no-messages", "bad-role", "zero-max-tokens"],
)
def test_malformed_requests_are_invalid(client: httpx.Client, request_body: dict[str, Any]) -> None:
    assert_error(client.post("/v1/messages", json=request_body), 400, "invalid_request_error")


def test_a_global_cache_entry_after_narrower_content_is_invalid(client: httpx.Client) -> None:
    """As Anthropic answered Claude Code's call through AMP (#226)."""
    tool = {"name": "look", "input_schema": {"type": "object"}}
    prompt = {
        "type": "text",
        "text": "Be brief.",
        "cache_control": {"type": "ephemeral", "scope": "global"},
    }
    first = {"type": "text", "text": "You are an agent."}

    for body in (ask("Hi", tools=[tool], system=[prompt]), ask("Hi", system=[first, prompt])):
        response = client.post("/v1/messages", json=body)
        assert_error(response, 400, "invalid_request_error")
        assert "cache_control.scope" in response.json()["error"]["message"]
    assert client.post("/v1/messages", json=ask("Hi", system=[prompt, first])).is_success


def test_a_system_message_is_valid_after_the_first_message(client: httpx.Client) -> None:
    system = {"role": "system", "content": "The time is noon."}
    user = {"role": "user", "content": "Hi"}

    assert client.post("/v1/messages", json=ask("", messages=[user, system])).is_success
    refused = client.post("/v1/messages", json=ask("", messages=[system, user]))
    assert_error(refused, 400, "invalid_request_error")


def test_a_body_that_is_not_json_is_invalid(client: httpx.Client) -> None:
    response = client.post("/v1/messages", content=b"not json")

    assert_error(response, 400, "invalid_request_error")


def test_a_request_without_anthropic_version_is_invalid(client: httpx.Client) -> None:
    response = client.post(
        "/v1/messages", json=ask("Say hello."), headers={"anthropic-version": ""}
    )

    assert_error(response, 400, "invalid_request_error")
    assert "anthropic-version" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    ("prompt", "status", "error_type"),
    [
        ("Trigger an invalid request error.", 400, "invalid_request_error"),
        ("Trigger an authentication error.", 401, "authentication_error"),
        ("Trigger a permission error.", 403, "permission_error"),
        ("Trigger a not found error.", 404, "not_found_error"),
        ("Trigger a rate limit error.", 429, "rate_limit_error"),
        ("Trigger an api error.", 500, "api_error"),
        ("Trigger an overloaded error.", 529, "overloaded_error"),
    ],
)
@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "stream"])
def test_scripted_errors_come_back_as_json_also_when_streaming(
    client: httpx.Client, prompt: str, status: int, error_type: str, streaming: bool
) -> None:
    response = client.post("/v1/messages", json=ask(prompt, stream=streaming))

    assert_error(response, status, error_type)


def test_a_rate_limit_error_says_when_to_retry(client: httpx.Client) -> None:
    response = client.post("/v1/messages", json=ask("Trigger a rate limit error."))

    assert response.headers["retry-after"] == "7"


def test_an_unknown_path_is_a_not_found_error(client: httpx.Client) -> None:
    assert_error(client.post("/v1/complete", json={}), 404, "not_found_error")


def test_with_an_api_key_set_only_that_key_is_accepted() -> None:
    with serve(create_app(api_key=DUMMY_KEY)) as url, httpx.Client(base_url=url) as http:
        version = {"anthropic-version": "2023-06-01"}
        missing = http.post("/v1/messages", json=ask("Say hello."), headers=version)
        wrong = http.post(
            "/v1/messages",
            json=ask("Say hello."),
            headers={**version, "x-api-key": "dummy-secret-1111"},
        )
        as_header = http.post(
            "/v1/messages", json=ask("Say hello."), headers={**version, "x-api-key": DUMMY_KEY}
        )
        as_bearer = http.post(
            "/v1/messages",
            json=ask("Say hello."),
            headers={**version, "authorization": f"Bearer {DUMMY_KEY}"},
        )

    assert_error(missing, 401, "authentication_error")
    assert_error(wrong, 401, "authentication_error")
    assert as_header.status_code == 200
    assert as_bearer.status_code == 200
    # The error never shows the key it expected.
    assert DUMMY_KEY not in missing.text
    assert DUMMY_KEY not in wrong.text
