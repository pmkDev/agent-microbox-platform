"""The real-model form of the suite: its cases, its comparison by shape, and the fake Ollama."""

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from amp_conformance import (
    REAL_MODEL_CASES,
    Exchange,
    HopChain,
    RealModelSuite,
    check_case,
    normalize_by_shape,
    ollama_like,
    real_model_cases,
    serve_asgi,
)

MODEL = "gpt-oss:20b"


def exchange(body: dict[str, Any], *, status: int = 200, streamed: bool = False) -> Exchange:
    return Exchange("/v1/messages", status, httpx.Headers(), body, streamed)


def message(*content: dict[str, Any], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "content": list(content),
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 50, "output_tokens": 9},
    }


WEATHER_CALL = {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {"city": "X"}}


def test_the_cases_are_the_non_streaming_and_streaming_core_cases_for_the_model() -> None:
    cases = real_model_cases(MODEL)

    assert tuple(case.name for case in cases) == REAL_MODEL_CASES
    assert {case.body["model"] for case in cases} == {MODEL}
    assert all(case.body["temperature"] == 0 for case in cases)
    assert all(case.body["max_tokens"] >= 1024 for case in cases), "room to think first"
    assert {case.name for case in cases if case.body.get("stream")} == {
        "streaming-text",
        "streaming-tool-use",
    }


def test_two_answers_in_other_words_have_the_same_shape() -> None:
    one = message(
        {"type": "thinking", "thinking": "The user greets."}, {"type": "text", "text": "Hello!"}
    )
    other = message({"type": "text", "text": "Hi there, how can I help?"})
    other["usage"] = {"input_tokens": 61, "output_tokens": 3}

    assert normalize_by_shape(exchange(one)) == normalize_by_shape(exchange(other))


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        (message({"type": "text", "text": "  "}), "no answer"),
        (message({"type": "text", "text": "Hello"}, stop_reason="max_tokens"), "cut off"),
        (message(WEATHER_CALL, stop_reason="tool_use"), "a tool call instead of an answer"),
        (
            {**message({"type": "text", "text": "Hello"}), "usage": {"output_tokens": 0}},
            "no output tokens counted",
        ),
        (
            message({"type": "text", "text": "Hello"}, {"type": "image", "source": {}}),
            "another kind of block",
        ),
    ],
)
def test_a_different_shape_is_told_apart(changed: dict[str, Any], why: str) -> None:
    answer = message({"type": "text", "text": "Hello"})

    assert normalize_by_shape(exchange(answer)) != normalize_by_shape(exchange(changed)), why


def test_a_tool_call_must_name_the_same_tool_with_complete_input() -> None:
    call = message(WEATHER_CALL, stop_reason="tool_use")
    with_preamble = message(
        {"type": "text", "text": "Let me look that up."}, WEATHER_CALL, stop_reason="tool_use"
    )
    incomplete = message({**WEATHER_CALL, "input": {}}, stop_reason="tool_use")
    other_tool = message({**WEATHER_CALL, "name": "book_table"}, stop_reason="tool_use")

    assert normalize_by_shape(exchange(call)) == normalize_by_shape(exchange(with_preamble))
    assert normalize_by_shape(exchange(call)) != normalize_by_shape(exchange(incomplete))
    assert normalize_by_shape(exchange(call)) != normalize_by_shape(exchange(other_tool))


def test_streamed_and_not_streamed_are_told_apart() -> None:
    answer = message({"type": "text", "text": "Hello"})

    assert normalize_by_shape(exchange(answer)) != normalize_by_shape(
        exchange(answer, streamed=True)
    )


@pytest.fixture(scope="module")
def fake_ollama() -> Iterator[str]:
    with serve_asgi(ollama_like(MODEL)) as url:
        yield url


def test_the_fake_ollama_has_ollamas_quirks(fake_ollama: str) -> None:
    with httpx.Client(base_url=fake_ollama) as client:
        no_credential = client.post(
            "/v1/messages",
            json={
                "model": MODEL,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
        count_tokens = client.post("/v1/messages/count_tokens", json={"model": MODEL})
        tags = client.get("/api/tags")
        other_model = client.post(
            "/v1/messages",
            json={"model": "claude-haiku-5-5", "max_tokens": 64, "messages": []},
        )

    assert no_credential.status_code == 200, "no credential and no anthropic-version needed"
    assert no_credential.json()["model"] == MODEL
    assert (count_tokens.status_code, count_tokens.text) == (404, "404 page not found")
    assert count_tokens.headers["content-type"] == "text/plain"
    assert other_model.status_code == 404
    assert other_model.json()["error"]["type"] == "not_found_error"
    assert [listed["name"] for listed in tags.json()["models"]] == [MODEL]


class TestDirectAgainstItself(RealModelSuite):
    """Zero hops: the fake Ollama compared with itself passes every real-model case."""

    cases = real_model_cases(MODEL)

    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, fake_ollama: str) -> HopChain:
        return HopChain(entry_url=fake_ollama, upstream_url=fake_ollama, name="fake Ollama")


def test_the_mock_model_name_does_not_reach_the_fake_ollama(fake_ollama: str) -> None:
    chain = HopChain(entry_url=fake_ollama, upstream_url=fake_ollama)
    with pytest.raises(AssertionError, match="status 404"):
        check_case(chain, real_model_cases("claude-haiku-5-5")[0])
