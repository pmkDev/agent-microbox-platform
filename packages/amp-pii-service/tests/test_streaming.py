"""Streaming re-identification: ``stream: true`` through PII service -> key proxy -> mock.

The mock echoes the pseudonymized request (as text and inside a tool call's input) and
cuts its deltas where a test says, so pseudonyms the PII service issued come back split
across deltas. What the client gets must read as if the upstream had seen the values.
"""

import asyncio
import itertools
import json
import random
import threading
from collections.abc import AsyncIterator, Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from amp_conformance import ServerSentEvent, assemble_stream, parse_sse, serve_asgi
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.app import PII_DETECTIONS_HEADER, session_key
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.testing import (
    DUMMY_KEY,
    FORWARDER,
    Recorder,
    ServePii,
    forwarder_headers,
    key_proxy_in_front_of,
    recording,
)
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

REPOSITORY = Path(__file__).resolve().parents[3]
MODEL = "claude-haiku-5-5"
PREFIX = "You said: "

Split = Callable[[str], list[str]]
#: ``echo_chain(split_text, split_json)``: the key proxy in front of the echoing mock.
EchoChain = Callable[..., AbstractContextManager[tuple[str, Recorder]]]


def echo(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The mock's reply: the last user text, as text and as a tool call's input."""
    said = body["messages"][-1]["content"]
    return [
        {"type": "text", "text": PREFIX + said},
        {"type": "tool_use", "id": "toolu_echo_0001", "name": "note", "input": {"note": said}},
    ]


def at(*points: int) -> Split:
    """Cut a string at these positions (those past its end are ignored)."""

    def split(text: str) -> list[str]:
        cuts = [0, *(p for p in points if 0 < p < len(text)), len(text)]
        return [text[a:b] for a, b in itertools.pairwise(cuts) if b > a]

    return split


def whole(text: str) -> list[str]:
    return [text]


@pytest.fixture
def echo_chain(tmp_path: Path) -> EchoChain:
    counter = itertools.count()

    @contextmanager
    def chain(
        split_text: Split = whole, split_json: Split = whole
    ) -> Generator[tuple[str, Recorder]]:
        recorder = Recorder()
        mock = create_mock_app(
            api_key=DUMMY_KEY, reply=echo, split_text=split_text, split_json=split_json
        )
        directory = tmp_path / f"key-proxy-{next(counter)}"
        directory.mkdir()
        with (
            serve_asgi(recording(mock, recorder)) as mock_url,
            key_proxy_in_front_of(mock_url, REPOSITORY, directory) as key_proxy_url,
        ):
            yield key_proxy_url, recorder

    return chain


def ask(text: str) -> dict[str, Any]:
    return {
        "model": MODEL,
        "max_tokens": 256,
        "stream": True,
        "messages": [{"role": "user", "content": text}],
    }


def stream(pii: str, run: str, text: str) -> tuple[list[ServerSentEvent], dict[str, Any]]:
    """The events the client got, and the message they assemble to (checked well-formed)."""
    with httpx.Client(base_url=pii, headers=forwarder_headers(run), timeout=30) as client:
        response = client.post("/v1/messages", json=ask(text))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    return events, assemble_stream(events)


def deltas(events: list[ServerSentEvent], field: str) -> list[str]:
    return [
        e.data["delta"][field]
        for e in events
        if e.data["type"] == "content_block_delta" and field in e.data["delta"]
    ]


def echoed(received: Recorder) -> str:
    """What the mock echoed as text: the pseudonymized request."""
    return PREFIX + received.bodies[-1]["messages"][-1]["content"]


def test_a_streamed_answer_tells_the_forwarder_how_many_values_its_request_held(
    echo_chain: EchoChain, serve_pii: ServePii
) -> None:
    with (
        echo_chain() as (upstream, _),
        serve_pii(upstream) as pii,
        httpx.Client(
            base_url=pii, headers=forwarder_headers("run-stream-count"), timeout=30
        ) as client,
    ):
        response = client.post("/v1/messages", json=ask("Ask Jonas Weber about it."))

    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers[PII_DETECTIONS_HEADER] == "1"


def test_a_pseudonym_split_across_two_deltas_is_re_identified(
    echo_chain: EchoChain, serve_pii: ServePii
) -> None:
    said = "Ask Jonas Weber about the release."
    with echo_chain(split_text=at(20)) as (upstream, received), serve_pii(upstream) as pii:
        events, message = stream(pii, "run-split-two", said)

    [pseudonym] = [m.group(0) for m in PATTERN.finditer(echoed(received))]
    start = echoed(received).index(pseudonym)
    assert start < 20 < start + len(pseudonym), "the mock cut the pseudonym in two"
    assert message["content"][0]["text"] == PREFIX + said
    assert message["content"][1]["input"] == {"note": said}
    assert not any("[[" in text for text in deltas(events, "text"))


def test_a_pseudonym_split_across_many_single_character_deltas_is_re_identified(
    echo_chain: EchoChain, serve_pii: ServePii
) -> None:
    said = "Ask Jonas Weber about the release."
    with (
        echo_chain(split_text=list, split_json=list) as (upstream, received),
        serve_pii(upstream) as pii,
    ):
        events, message = stream(pii, "run-split-many", said)

    assert len(PATTERN.findall(echoed(received))) == 1
    assert message["content"][0]["text"] == PREFIX + said
    assert message["content"][1]["input"] == {"note": said}
    # Text away from the pseudonym still goes out one character at a time.
    assert deltas(events, "text")[:4] == ["Y", "o", "u", " "]
    assert not any("[" in text for text in deltas(events, "text"))


def test_brackets_that_are_not_a_pseudonym_pass_unchanged(
    echo_chain: EchoChain, serve_pii: ServePii
) -> None:
    said = "Keep [[x]], [[NOT_A_TAG]], [ [ and [[PERSON_zzzzzz]] as written: [[PERSON_"
    with (
        echo_chain(split_text=list, split_json=list) as (upstream, received),
        serve_pii(upstream) as pii,
    ):
        events, message = stream(pii, "run-brackets", said)

    assert echoed(received) == PREFIX + said, "the request carried no PII"
    assert message["content"][0]["text"] == PREFIX + said
    assert message["content"][1]["input"] == {"note": said}
    # Held back only while it could still become a pseudonym: "[[" waits, "[[x" goes out.
    assert "[[x" in deltas(events, "text")
    # The unfinished one at the end of the block goes out before content_block_stop.
    assert deltas(events, "text")[-1] == "[[PERSON_"


@pytest.mark.parametrize("split", [list, at(8, 9, 20, 21, 22, 30)], ids=["characters", "points"])
def test_a_pseudonym_in_streamed_tool_call_json_is_re_identified_with_correct_escaping(
    echo_chain: EchoChain, serve_pii: ServePii, split: Split
) -> None:
    # A value with quotes, a backslash and non-ASCII characters, known to the session.
    value = 'Zoë "Zed" O\\Brien'
    store = InMemoryMappingStore(ttl_seconds=3600)
    asyncio.run(store.pseudonymize(session_key(FORWARDER, "run-escaping"), {value: "PERSON"}))
    said = f"Für \u201e{value}\u201c 😀, tab\there: {value}"
    with (
        echo_chain(split_json=split) as (upstream, received),
        serve_pii(upstream, store=store) as pii,
    ):
        _, message = stream(pii, "run-escaping", said)

    assert value not in echoed(received)
    assert len(set(PATTERN.findall(echoed(received)))) == 1
    assert message["content"][1]["input"] == {"note": said}
    assert message["content"][0]["text"] == PREFIX + said


def gated_upstream(gate: threading.Event, finished: threading.Event) -> Starlette:
    """Streams "Hello ", waits for ``gate`` (at most 10 s), streams the rest, sets ``finished``."""

    def sse(data: dict[str, Any]) -> bytes:
        return f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode()

    def text(piece: str) -> bytes:
        delta = {"type": "text_delta", "text": piece}
        return sse({"type": "content_block_delta", "index": 0, "delta": delta})

    async def events() -> AsyncIterator[bytes]:
        message = {"id": "msg_gated_0001", "type": "message", "role": "assistant"}
        usage = {"input_tokens": 3, "output_tokens": 1}
        yield sse({"type": "message_start", "message": {**message, "content": [], "usage": usage}})
        block = {"type": "text", "text": ""}
        yield sse({"type": "content_block_start", "index": 0, "content_block": block})
        yield text("Hello ")
        for _ in range(1000):
            if gate.is_set():
                break
            await asyncio.sleep(0.01)
        yield text("world.")
        yield sse({"type": "content_block_stop", "index": 0})
        end = {"stop_reason": "end_turn", "stop_sequence": None}
        yield sse({"type": "message_delta", "delta": end, "usage": {"output_tokens": 2}})
        yield sse({"type": "message_stop"})
        finished.set()

    async def messages(request: Request) -> StreamingResponse:
        return StreamingResponse(events(), media_type="text/event-stream")

    return Starlette(routes=[Route("/v1/messages", messages, methods=["POST"])])


def test_the_first_text_reaches_the_client_before_the_upstream_finishes(
    serve_pii: ServePii, tmp_path: Path
) -> None:
    gate, finished = threading.Event(), threading.Event()
    lines: list[str] = []
    with (
        serve_asgi(gated_upstream(gate, finished)) as upstream,
        key_proxy_in_front_of(upstream, REPOSITORY, tmp_path) as key_proxy,
        serve_pii(key_proxy) as pii,
        httpx.Client(base_url=pii, headers=forwarder_headers("run-early"), timeout=30) as client,
        client.stream("POST", "/v1/messages", json=ask("Say hello.")) as response,
    ):
        for line in response.iter_lines():
            lines.append(line)
            if '"Hello "' in line:
                assert not finished.is_set(), "the first text waited for the upstream to finish"
                gate.set()

    assert gate.is_set()
    message = assemble_stream(parse_sse("\n".join(lines)))
    assert message["content"] == [{"type": "text", "text": "Hello world."}]
    assert message["usage"] == {"input_tokens": 3, "output_tokens": 2}


def random_cuts(rng: random.Random) -> Split:
    """Cut every string at random points (a fresh choice for every string)."""

    def split(text: str) -> list[str]:
        points = rng.sample(range(1, max(2, len(text))), k=min(len(text) - 1, rng.randint(1, 12)))
        return at(*sorted(points))(text)

    return split


def test_true_streaming_and_buffered_replay_give_the_same_final_message(
    echo_chain: EchoChain, serve_pii: ServePii
) -> None:
    rng = random.Random(20261219)  # noqa: S311 - reproducible split points, not a secret
    value = 'Zoë "Zed" O\\Brien'
    store = InMemoryMappingStore(ttl_seconds=3600)
    asyncio.run(store.pseudonymize(session_key(FORWARDER, "run-modes"), {value: "PERSON"}))
    texts = [
        "Ask Jonas Weber about the release.",
        "Please email Erika Mustermann at erika.mustermann@example.com today.",
        f"Für \u201e{value}\u201c 😀 [[ and [[PERSON_zzzzzz]], then {value}.",
        "Call +49 30 12345678 or ask Jonas Weber: [[NOT]] [[PERSON_",
    ]
    with (
        echo_chain(split_text=random_cuts(rng), split_json=random_cuts(rng)) as (upstream, _),
        serve_pii(upstream, store=store) as streaming,
        serve_pii(upstream, store=store, stream_mode="buffered") as buffered,
    ):
        for said in texts * 6:
            _, streamed = stream(streaming, "run-modes", said)
            replay_events, replayed = stream(buffered, "run-modes", said)

            assert streamed == replayed
            assert streamed["content"][0]["text"] == PREFIX + said
            assert streamed["content"][1]["input"] == {"note": said}
            # The replay carries each block in one delta.
            assert len(deltas(replay_events, "text")) == 1
            assert len(deltas(replay_events, "partial_json")) == 1


def scripted_upstream(*events: dict[str, Any]) -> Starlette:
    """An upstream that streams exactly these events (``data`` objects) to every request."""

    async def stream_events() -> AsyncIterator[bytes]:
        for data in events:
            yield f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode()

    async def messages(request: Request) -> StreamingResponse:
        return StreamingResponse(stream_events(), media_type="text/event-stream")

    return Starlette(routes=[Route("/v1/messages", messages, methods=["POST"])])


def stream_from(
    upstream_app: Starlette, serve_pii: ServePii, run: str, **options: Any
) -> list[ServerSentEvent]:
    with (
        serve_asgi(upstream_app) as upstream,
        serve_pii(upstream, **options) as pii,
        httpx.Client(base_url=pii, headers=forwarder_headers(run)) as client,
    ):
        response = client.post("/v1/messages", json=ask("Say hello."))
    assert response.status_code == 200, response.text
    return parse_sse(response.text)


def known_pseudonym(store: InMemoryMappingStore, run: str, value: str) -> str:
    forward = asyncio.run(store.pseudonymize(session_key(FORWARDER, run), {value: "PERSON"}))
    return forward[value]


START: dict[str, Any] = {
    "type": "message_start",
    "message": {"id": "msg_scripted_0001", "type": "message", "role": "assistant", "content": []},
}


@pytest.mark.parametrize("mode", ["true-streaming", "buffered"])
def test_an_error_event_in_the_stream_is_re_identified(serve_pii: ServePii, mode: str) -> None:
    store = InMemoryMappingStore(ttl_seconds=3600)
    pseudonym = known_pseudonym(store, "run-error-event", "Jonas Weber")
    error = {"type": "overloaded_error", "message": f"cannot answer {pseudonym}"}
    upstream = scripted_upstream(START, {"type": "error", "error": error})

    got = stream_from(upstream, serve_pii, "run-error-event", store=store, stream_mode=mode)

    assert [e.data["type"] for e in got] == ["message_start", "error"]
    assert got[1].data["error"] == {
        "type": "overloaded_error",
        "message": "cannot answer Jonas Weber",
    }


@pytest.mark.parametrize("mode", ["true-streaming", "buffered"])
def test_a_pseudonym_written_with_json_escapes_is_re_identified(
    serve_pii: ServePii, mode: str
) -> None:
    store = InMemoryMappingStore(ttl_seconds=3600)
    pseudonym = known_pseudonym(store, "run-json-escapes", "Jonas Weber")
    escaped = "\\u005b\\u005b" + pseudonym.removeprefix("[[")
    partial = '{"' + pseudonym + '": "to ' + escaped + '"}'
    block: dict[str, Any] = {"type": "tool_use", "id": "toolu_scripted_0001", "name": "note"}
    # Cut inside each escape sequence and inside the pseudonym.
    pieces = [partial[:3], partial[3:28], partial[28:40], partial[40:43], partial[43:]]
    upstream = scripted_upstream(
        START,
        {"type": "content_block_start", "index": 0, "content_block": {**block, "input": {}}},
        *(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": piece},
            }
            for piece in pieces
        ),
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {}},
        {"type": "message_stop"},
    )

    got = stream_from(upstream, serve_pii, "run-json-escapes", store=store, stream_mode=mode)

    # Object keys stay as they are, as in a JSON answer; string values are re-identified.
    assert assemble_stream(got)["content"][0]["input"] == {pseudonym: "to Jonas Weber"}


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])
def test_every_line_ending_of_an_event_stream_is_understood_wherever_it_is_cut(
    ending: str, serve_pii: ServePii
) -> None:
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "content_block_stop", "index": 0},
    ]

    async def byte_by_byte() -> AsyncIterator[bytes]:
        for data in events:
            for byte in f"event: {data['type']}{ending}data: {json.dumps(data)}{ending * 2}":
                yield byte.encode()

    async def messages(request: Request) -> StreamingResponse:
        return StreamingResponse(byte_by_byte(), media_type="text/event-stream")

    app = Starlette(routes=[Route("/v1/messages", messages, methods=["POST"])])

    assert [event.data for event in stream_from(app, serve_pii, "run-endings")] == events
