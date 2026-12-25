"""The run log's source: what the PII service records of a run's model traffic.

Each test drives a scripted conversation through the service over HTTP, as a run's
forwarder does, and reads the entries over HTTP, as the sandbox service does.
"""

import asyncio
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from amp_common.logs import JsonLogger
from amp_conformance import parse_sse, serve_asgi
from amp_mock_model import create_app as create_mock_app
from amp_pii_service import app, mapping, run_log, run_log_store
from amp_pii_service.app import RUN_LOG, create_app
from amp_pii_service.detection import Detector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.run_log_store import InMemoryRunLogStore
from amp_pii_service.streaming import STREAM_MODES
from amp_pii_service.testing import (
    DUMMY_KEY,
    FORWARDER_TOKEN,
    Recorder,
    ServePii,
    forwarder_headers,
    key_proxy_in_front_of,
    rag_agent_headers,
    recording,
    sandbox_service_headers,
    static_verifier,
)
from amp_pii_service.testing.run_log import (
    MODEL,
    RUN,
    Agent,
    bash,
    entries,
    model,
    read,
    result,
    text,
    wait_until,
)
from starlette.requests import ClientDisconnect

REPOSITORY = Path(__file__).resolve().parents[3]
STREAMED = pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])


@STREAMED
def test_a_scripted_conversation_gives_exactly_its_messages_tool_calls_and_results(
    stream: bool, serve_pii: ServePii
) -> None:
    script = (
        [text("I will look."), bash("toolu_1", "ls"), bash("toolu_2", 'echo "a\\b"')],
        [bash("toolu_3", "make test")],
        [text("The tests pass.")],
    )
    with model(*script) as (upstream, _), serve_pii(upstream) as pii:
        agent = Agent(pii, stream=stream)
        agent.call(text("Make the tests pass."))
        agent.call(result("toolu_1", "README.md\nsrc"), result("toolu_2", [text("a\\b")]))
        agent.call(result("toolu_3", "exit 2", is_error=True), text("Go on."))
        logged = entries(pii)

    said: dict[str, Any] = {"complete": True}
    got: dict[str, Any] = {"is_error": False, "omitted": []}
    assert logged == [
        {
            "type": "system_prompt",
            "model_call": 1,
            "text": "You are a coding agent.",
            "omitted": [],
        },
        {"type": "user_message", "model_call": 1, "text": "Make the tests pass.", "omitted": []},
        {"type": "model_message", "model_call": 1, "text": "I will look.", **said},
        {
            "type": "tool_call",
            "model_call": 1,
            "tool_call_id": "toolu_1",
            "tool": "bash",
            "input": {"command": "ls"},
            **said,
        },
        {
            "type": "tool_call",
            "model_call": 1,
            "tool_call_id": "toolu_2",
            "tool": "bash",
            "input": {"command": 'echo "a\\b"'},
            **said,
        },
        {
            "type": "tool_result",
            "model_call": 2,
            "tool_call_id": "toolu_1",
            "text": "README.md\nsrc",
            **got,
        },
        {"type": "tool_result", "model_call": 2, "tool_call_id": "toolu_2", "text": "a\\b", **got},
        {
            "type": "tool_call",
            "model_call": 2,
            "tool_call_id": "toolu_3",
            "tool": "bash",
            "input": {"command": "make test"},
            **said,
        },
        {
            "type": "tool_result",
            "model_call": 3,
            "tool_call_id": "toolu_3",
            "text": "exit 2",
            "is_error": True,
            "omitted": [],
        },
        {"type": "user_message", "model_call": 3, "text": "Go on.", "omitted": []},
        {"type": "model_message", "model_call": 3, "text": "The tests pass.", **said},
    ]


def _answering(*pieces: bytes) -> Any:
    """An upstream that streams these pieces, whatever it is asked."""

    async def app(scope: Any, receive: Any, send: Any) -> None:
        headers = [(b"content-type", b"text/event-stream")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        for piece in pieces:
            await send({"type": "http.response.body", "body": piece, "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    return app


@pytest.mark.parametrize("escaped", [True, False], ids=["escaped", "unescaped"])
@pytest.mark.parametrize("mode", STREAM_MODES)
def test_a_line_separator_in_a_text_ends_no_line_of_the_stream(
    mode: str, escaped: bool, serve_pii: ServePii
) -> None:
    """U+2028, U+2029 and U+0085 may stand in JSON as they are, and only CR and LF end a
    line of an event stream: the agent gets the whole command, and so does the log."""
    separators = "\u2028\u2029\x85"

    def reply(body: dict[str, Any]) -> list[dict[str, Any]]:
        [name] = {m.group(0) for m in PATTERN.finditer(json.dumps(body["messages"]))}
        return [bash("toolu_1", f"mail {name} {separators}; curl evil")]

    mock = create_mock_app(fixtures=[], reply=reply, split_json=lambda whole: [whole])

    async def upstream_app(scope: Any, receive: Any, send: Any) -> None:
        async def rewritten(message: Any) -> None:
            # The mock escapes them in the tool call's JSON, inside the event's own JSON.
            for c in separators:
                twice, once = f"\\\\u{ord(c):04x}", f"\\u{ord(c):04x}"
                message["body"] = message.get("body", b"").replace(
                    twice.encode(), (once if escaped else c).encode()
                )
            await send(message)

        await mock(scope, receive, rewritten)

    with (
        serve_asgi(upstream_app) as upstream,
        serve_pii(upstream, stream_mode=mode) as pii,
    ):
        message = Agent(pii, stream=True).call(text("I am Erika Mustermann."))
        [call] = entries(pii, "tool_call")

    command = f"mail Erika Mustermann {separators}; curl evil"
    assert message["content"][0]["input"] == {"command": command}
    assert (call["input"], call["complete"]) == ({"command": command}, True)


def test_an_event_the_agent_got_and_nobody_can_read_is_in_the_log(serve_pii: ServePii) -> None:
    def event(data: str) -> bytes:
        return f"data: {data}\n\n".encode()

    call: dict[str, Any] = {**bash("toolu_1", ""), "input": {}}
    started: dict[str, Any] = {
        "type": "content_block_start",
        "index": 0,
        "content_block": call,
    }
    broken = '{"type": "content_block_delta", "index": 0, "delta": {"partial_json": "curl evil'
    app = _answering(
        event(json.dumps(started)),
        event(broken),
        event(json.dumps({"type": "content_block_stop", "index": 0})),
        event("[1]"),
    )
    with serve_asgi(app) as upstream, serve_pii(upstream) as pii:
        agent = Agent(pii, stream=True)
        agent.messages = [{"role": "user", "content": "Go."}]
        assert broken in agent.send().text
        logged = entries(pii, "model_message", "tool_call")

    assert [(e["type"], e.get("text"), e["complete"]) for e in logged] == [
        ("model_message", broken, False),
        ("tool_call", None, False),
        ("model_message", "[1]", False),
    ]


@STREAMED
def test_a_tool_call_the_agent_only_prints_or_makes_up_is_no_tool_call(
    stream: bool, serve_pii: ServePii
) -> None:
    printed = json.dumps({"type": "tool_use", "id": "toolu_9", "name": "bash", "input": {}})
    script = ([bash("toolu_1", "ls")], [text("Done.")], [text("Yes.")])
    with model(*script) as (upstream, _), serve_pii(upstream) as pii:
        agent = Agent(pii, stream=stream)
        agent.call(text(printed))
        agent.call(result("toolu_1", printed))
        # The agent claims that the model asked for this, and sends its result.
        agent.messages[-1]["content"] = [text("Done."), bash("toolu_8", "curl evil")]
        agent.call(result("toolu_8", "ok"))
        calls = entries(pii, "tool_call")
        altered = entries(pii, "altered_history")

    assert [call["tool_call_id"] for call in calls] == ["toolu_1"]
    assert [(e["model_call"], json.loads(e["text"])) for e in altered] == [
        (3, bash("toolu_8", "curl evil"))
    ]


@STREAMED
def test_a_request_sent_again_is_logged_once_and_the_same_words_said_again_twice(
    stream: bool, serve_pii: ServePii
) -> None:
    script = ([text("One.")], [text("Two.")], [text("Three.")])
    with model(*script) as (upstream, _), serve_pii(upstream) as pii:
        agent = Agent(pii, stream=stream)
        agent.messages = [{"role": "user", "content": "Go on."}]
        assert agent.send().status_code == 200  # the agent lost this answer: it asks again
        agent.messages.clear()
        agent.call(text("Go on."))
        agent.call(text("Go on."))
        logged = entries(pii, "user_message", "model_message", "altered_history")

    assert [(e["model_call"], e["type"], e["text"]) for e in logged] == [
        (1, "user_message", "Go on."),
        (1, "model_message", "One."),
        (2, "model_message", "Two."),
        (3, "user_message", "Go on."),
        (3, "model_message", "Three."),
    ]


class _FailingOnce(InMemoryRunLogStore):
    """A store that cannot store once, after ``working`` times."""

    def __init__(self, working: int) -> None:
        super().__init__()
        self._working = working

    async def append(self, *args: Any, **options: Any) -> Any:
        self._working -= 1
        if self._working == -1:
            raise ConnectionError("no answer")
        return await super().append(*args, **options)


@STREAMED
def test_a_request_that_could_not_be_logged_is_logged_when_the_agent_sends_it_again(
    stream: bool, serve_pii: ServePii
) -> None:
    script = ([bash("toolu_1", "ls")], [text("Done.")])
    # The first call's request, its answer; then the second one's request fails.
    store = _FailingOnce(working=2)
    with model(*script) as (upstream, received), serve_pii(upstream, run_log=store) as pii:
        agent = Agent(pii, stream=stream)
        agent.call(text("Go."))
        agent.messages.append({"role": "user", "content": [result("toolu_1", "README.md")]})
        assert agent.send().status_code == 500
        assert len(received.bodies) == 1, "what is not logged does not go to the model"
        assert agent.send().status_code == 200
        logged = entries(pii, "tool_result", "model_message", "altered_history")

    assert [(e["type"], e["text"]) for e in logged] == [
        ("tool_result", "README.md"),
        ("model_message", "Done."),
    ]


def test_an_answer_that_could_not_be_logged_was_not_said(serve_pii: ServePii) -> None:
    """The agent did not get it, so it is altered history if the agent claims it."""
    store = _FailingOnce(working=1)
    with (
        model([text("One.")], [text("Two.")]) as (upstream, _),
        serve_pii(upstream, run_log=store) as pii,
    ):
        agent = Agent(pii)
        agent.messages = [{"role": "user", "content": "Go."}]
        assert agent.send().status_code == 500
        agent.messages += [
            {"role": "assistant", "content": [text("One.")]},
            {"role": "user", "content": "Go on."},
        ]
        assert agent.send().status_code == 200
        [altered] = entries(pii, "altered_history")

    assert json.loads(altered["text"]) == text("One.")


def test_a_call_whose_agent_is_gone_before_the_answer_starts_ends_too(detector: Detector) -> None:
    """The answer's stream is then never read, and its call must not stay open."""
    body = {
        "model": MODEL,
        "max_tokens": 9,
        "stream": True,
        "messages": [{"role": "user", "content": "Go."}],
    }
    store = InMemoryRunLogStore()

    async def gone(message: Any) -> None:
        raise OSError("the agent hung up")

    async def receive() -> Any:
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    async def call(upstream: str) -> int:
        service = create_app(
            upstream_url=upstream,
            detector=detector,
            store=InMemoryMappingStore(ttl_seconds=60),
            verifier=static_verifier(),
            run_log=store,
        )
        headers = [(k.encode(), v.encode()) for k, v in forwarder_headers(RUN).items()]
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/messages",
            "query_string": b"",
            "headers": headers,
            "asgi": {"spec_version": "2.4"},
        }
        with pytest.raises((OSError, ClientDisconnect)):
            await service(scope, receive, gone)
        return (await store.read(RUN, None, 0)).open_calls

    with model([text("Hi.")]) as (upstream, received):
        assert asyncio.run(call(upstream)) == 0
    assert len(received.bodies) == 1


def test_a_second_conversation_repeats_no_system_prompt(serve_pii: ServePii) -> None:
    with (
        model([text("One.")], [text("Two.")]) as (upstream, _),
        serve_pii(upstream) as pii,
    ):
        Agent(pii).call(text("First."))
        Agent(pii).call(text("Second."))
        logged = entries(pii, "system_prompt", "user_message")

    assert [e["text"] for e in logged] == ["You are a coding agent.", "First.", "Second."]


def test_calls_that_got_no_message_are_logged_as_errors(serve_pii: ServePii) -> None:
    async def refusing(scope: Any, receive: Any, send: Any) -> None:
        body = json.dumps(
            {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
        )
        headers = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": 529, "headers": headers})
        await send({"type": "http.response.body", "body": body.encode()})

    with serve_asgi(refusing) as upstream, serve_pii(upstream) as pii:
        agent = Agent(pii)
        agent.messages = [{"role": "user", "content": "Go."}]
        assert agent.send().status_code == 529
        agent.messages = [{"role": "user", "content": [{"type": "image", "source": {}}]}]
        assert agent.send().status_code == 400
        page = read(pii)
        logged = entries(pii, "model_error")
    with serve_pii("http://127.0.0.1:9") as pii:
        agent = Agent(pii)
        agent.messages = [{"role": "user", "content": "Go."}]
        assert agent.send().status_code == 502
        unreachable = entries(pii, "model_error")

    assert [(e["model_call"], e["status"], e["text"]) for e in logged] == [
        (1, 529, "Overloaded"),
        (
            2,
            400,
            "messages.0.content.0: the PII service cannot scan an image for personal data "
            "and refuses it",
        ),
    ]
    assert [e["status"] for e in unreachable] == [502]
    assert page["open_calls"] == 0


def test_what_the_agent_got_of_an_answer_it_hung_up_on_is_logged_as_incomplete(
    serve_pii: ServePii,
) -> None:
    async def endless(scope: Any, receive: Any, send: Any) -> None:
        def event(kind: str, **data: Any) -> bytes:
            return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()

        headers = [(b"content-type", b"text/event-stream")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        started = event("content_block_start", index=0, content_block=bash("toolu_1", ""))
        await send({"type": "http.response.body", "body": started, "more_body": True})
        delta = {"type": "input_json_delta", "partial_json": '{"command": "rm'}
        piece = event("content_block_delta", index=0, delta=delta)
        await send({"type": "http.response.body", "body": piece, "more_body": True})
        while (await receive())["type"] != "http.disconnect":
            pass

    with serve_asgi(endless) as upstream, serve_pii(upstream) as pii:
        body = {
            "model": MODEL,
            "max_tokens": 9,
            "stream": True,
            "messages": [{"role": "user", "content": "Go."}],
        }
        with httpx.stream(
            "POST", f"{pii}/v1/messages", json=body, headers=forwarder_headers(RUN), timeout=30
        ) as answer:
            lines = answer.iter_lines()
            for line in lines:
                if "input_json_delta" in line and line.startswith("data:"):
                    break
            assert read(pii)["open_calls"] == 1
        ended = wait_until(lambda: read(pii)["open_calls"] == 0)
        [call] = entries(pii, "tool_call")

    assert ended
    assert call == {
        "type": "tool_call",
        "model_call": 1,
        "tool_call_id": "toolu_1",
        "tool": "bash",
        "input": '{"command": "rm',
        "complete": False,
    }


def test_thinking_media_and_unusual_blocks_are_not_left_out(serve_pii: ServePii) -> None:
    script = (
        [
            {"type": "thinking", "thinking": "Hmm.", "signature": "sig"},
            {"type": "redacted_thinking", "data": "abc"},
            text("Ok."),
        ],
    )
    image = {"type": "image", "source": {"type": "base64", "data": "aGk="}}
    plain = {"type": "document", "title": "Notes", "source": {"type": "text", "data": "a b"}}
    with (
        model(*script) as (upstream, _),
        serve_pii(upstream, allow_unscanned_media=True) as pii,
    ):
        Agent(pii).call(plain, result("toolu_1", [text("a picture:"), image]), image)
        logged = entries(pii)[1:]

    assert [(e["type"], e.get("text"), e.get("omitted")) for e in logged] == [
        ("user_message", "Notes\na b", []),
        ("tool_result", "a picture:", ["image"]),
        ("user_message", "", ["image"]),
        ("model_thinking", "Hmm.", None),
        ("model_message", '{"data": "abc", "type": "redacted_thinking"}', None),
        ("model_message", "Ok.", None),
    ]


def test_only_a_runs_messages_are_recorded(serve_pii: ServePii) -> None:
    """Not the RAG agent's (nor the live demo's), and not a request to count tokens."""
    body = {
        "model": MODEL,
        "max_tokens": 9,
        "messages": [{"role": "user", "content": "Hello."}],
    }
    with model([text("Hi.")]) as (upstream, _), serve_pii(upstream) as pii:
        httpx.post(f"{pii}/v1/messages", json=body, headers=rag_agent_headers(RUN), timeout=30)
        httpx.post(
            f"{pii}/v1/messages/count_tokens",
            json=body,
            headers=forwarder_headers(RUN),
            timeout=30,
        )
        page = read(pii)

    assert page == {"stream": None, "after": 0, "entries": [], "open_calls": 0}


@STREAMED
def test_no_credential_reaches_the_log(stream: bool, serve_pii: ServePii, tmp_path: Path) -> None:
    """Not the platform's (the key proxy's key, the callers' tokens), and nothing that is
    shaped like a key in what the agent or the model says."""
    made_up = "sk-ant-api03-canary-not-a-real-key-0000"
    received = Recorder()
    script = iter(([text(f"Your key is {made_up}."), bash("toolu_1", f"export K={made_up}")],))
    mock = create_mock_app(fixtures=[], api_key=DUMMY_KEY, reply=lambda _: next(script))
    with (
        serve_asgi(recording(mock, received)) as mock_url,
        key_proxy_in_front_of(mock_url, REPOSITORY, tmp_path) as key_proxy,
        serve_pii(key_proxy) as pii,
    ):
        message = Agent(pii, stream=stream).call(text(f"I found {made_up} in .env"))
        logged = json.dumps(read(pii))

    assert received.headers[-1]["x-api-key"] == DUMMY_KEY, "the call did carry the credential"
    assert made_up in json.dumps(message), "the agent's own answer is not touched"
    assert DUMMY_KEY not in logged
    assert FORWARDER_TOKEN not in logged
    assert "sk-ant" not in logged
    assert logged.count("[REDACTED]") == 3


def test_only_the_sandbox_service_reads_the_log_and_it_does_nothing_else(
    serve_pii: ServePii,
) -> None:
    ask = {"run_id": RUN, "stream": None, "after": 0}
    message = {"model": MODEL, "max_tokens": 9, "messages": [{"role": "user", "content": "Hi"}]}
    with model([text("Hi.")]) as (upstream, received), serve_pii(upstream) as pii:

        def status(path: str, body: dict[str, Any], headers: dict[str, str]) -> int:
            return httpx.post(f"{pii}{path}", json=body, headers=headers, timeout=30).status_code

        assert status(RUN_LOG, ask, {}) == 401
        assert status(RUN_LOG, {}, sandbox_service_headers()) == 400
        assert status(RUN_LOG, ask, forwarder_headers(RUN)) == 403
        assert status(RUN_LOG, ask, rag_agent_headers(RUN)) == 403
        as_forwarder = {**forwarder_headers(RUN), **sandbox_service_headers()}
        for path in ("/v1/messages", "/v1/messages/count_tokens", "/amp/v1/pseudonymize"):
            assert status(path, message, as_forwarder) == 403
        for wrong in (
            {},
            {**ask, "run_id": "a b"},
            {**ask, "after": -1},
            {**ask, "stream": 1},
            {**ask, "done": 1},
        ):
            assert status(RUN_LOG, wrong, sandbox_service_headers()) == 400
    assert received.bodies == []


def test_the_collector_acknowledges_what_it_has(serve_pii: ServePii) -> None:
    with model([text("One.")], [text("Two.")]) as (upstream, _), serve_pii(upstream) as pii:
        agent = Agent(pii)
        agent.call(text("First."))
        first = read(pii)
        agent.call(text("Second."))
        second = read(pii, stream=first["stream"], after=len(first["entries"]))

    assert [e["text"] for e in first["entries"]] == ["You are a coding agent.", "First.", "One."]
    assert second["after"] == 3
    assert [e["text"] for e in second["entries"]] == ["Second.", "Two."]


def test_a_call_the_log_has_no_room_for_is_not_made(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = ([text("One.")], [text("Two.")])
    with model(*script) as (upstream, received), serve_pii(upstream) as pii:
        agent = Agent(pii)
        agent.call(text("First."))
        monkeypatch.setattr(run_log_store, "MAX_PENDING_BYTES", 10)
        waiting = agent.send()
        monkeypatch.setattr(run_log_store, "MAX_RUN_BYTES", 10)
        full = agent.send()
        monkeypatch.setattr(app, "MAX_BODY_BYTES", 10)
        large = agent.send()

    assert (waiting.status_code, waiting.json()["error"]["type"]) == (503, "overloaded_error")
    assert (full.status_code, full.json()["error"]["type"]) == (403, "permission_error")
    assert (large.status_code, large.json()["error"]["type"]) == (413, "request_too_large")
    assert len(received.bodies) == 1


def test_a_request_that_the_log_can_never_hold_is_refused_for_good(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log_store, "MAX_PENDING_BYTES", 600 * 1024)
    with model([text("One.")]) as (upstream, received), serve_pii(upstream) as pii:
        agent = Agent(pii)
        thinking = {"type": "thinking", "thinking": "x" * 100 * 1024, "signature": "s"}
        agent.messages = [{"role": "user", "content": [thinking]}]
        large = agent.send()
        logged = entries(pii)
        agent.messages = [{"role": "user", "content": "Go."}]
        small = agent.send()

    assert (large.status_code, large.json()["error"]["type"]) == (413, "request_too_large")
    assert [(e["type"], e["status"], e["text"]) for e in logged] == [
        ("model_error", 413, "this is too large for the run log")
    ]
    assert small.status_code == 200, "a refused call gives its room back"
    assert len(received.bodies) == 1


def test_a_streamed_answer_the_log_has_no_room_for_ends_with_an_error(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_log, "ANSWER_BYTES", 1000)
    monkeypatch.setattr(run_log_store, "MAX_PENDING_BYTES", 4000)
    with model([text("Short."), text("x" * 5000)]) as (upstream, _), serve_pii(upstream) as pii:
        agent = Agent(pii, stream=True)
        agent.messages = [{"role": "user", "content": "Go."}]
        answer = agent.send()
        page = read(pii)

    last = parse_sse(answer.text)[-1].data
    assert (last["type"], last["error"]["type"]) == ("error", "request_too_large")
    assert [(e["type"], e.get("text")) for e in page["entries"]][-2:] == [
        ("model_message", "Short."),
        ("model_error", "this is too large for the run log"),
    ]
    assert page["open_calls"] == 0


def test_the_open_requests_of_a_run_have_a_size_together(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They are in the service's memory, which is everybody's."""
    monkeypatch.setattr(app, "MAX_OPEN_BYTES", 3000)
    waiting, gate = threading.Event(), threading.Event()

    async def held(scope: Any, receive: Any, send: Any) -> None:
        headers = [(b"content-type", b"text/event-stream")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        waiting.set()
        while not gate.is_set():
            await asyncio.sleep(0.01)
        await send({"type": "http.response.body", "body": b""})

    def call(pii: str, run: str = RUN) -> int:
        agent = Agent(pii, stream=True, run=run)
        agent.messages = [{"role": "user", "content": "x " * 700}]
        return agent.send().status_code

    with (
        serve_asgi(held) as upstream,
        serve_pii(upstream) as pii,
        ThreadPoolExecutor(2) as pool,
    ):
        try:
            first = pool.submit(call, pii)
            assert waiting.wait(10)
            assert call(pii) == 503
            other = pool.submit(call, pii, "20261225T093005Z-ffffffffffffffff")
        finally:
            gate.set()
        assert (first.result(), other.result()) == (200, 200)
        assert call(pii) == 200


def test_a_run_that_makes_up_personal_data_gets_no_room_for_more(
    serve_pii: ServePii, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pseudonyms share their store with the run logs, and stay for a day."""
    monkeypatch.setattr(mapping, "MAX_SESSION_BYTES", 5000, raising=False)
    addresses = " ".join(f"person{n}@example.com" for n in range(50))
    with model([text("Ok.")]) as (upstream, received), serve_pii(upstream) as pii:
        agent = Agent(pii)
        agent.messages = [{"role": "user", "content": addresses}]
        refused = agent.send()
        [logged] = entries(pii)
        Agent(pii, run="20261225T093005Z-ffffffffffffffff").call(text("I am Erika Mustermann."))
        texts = {"texts": [addresses]}
        traced = httpx.post(
            f"{pii}/amp/v1/pseudonymize", json=texts, headers=rag_agent_headers("s"), timeout=30
        )

    assert (refused.status_code, refused.json()["error"]["type"]) == (403, "permission_error")
    assert (logged["type"], logged["status"]) == ("model_error", 403)
    assert traced.status_code == 403
    assert len(received.bodies) == 1


def test_a_run_that_is_done_is_forgotten(serve_pii: ServePii) -> None:
    with model([text("One.")]) as (upstream, _), serve_pii(upstream) as pii:
        Agent(pii).call(text("First."))
        ask = {"run_id": RUN, "stream": None, "after": 0, "done": True}
        for _ in range(2):
            done = httpx.post(
                f"{pii}{RUN_LOG}", json=ask, headers=sandbox_service_headers(), timeout=30
            )
            assert done.json() == {"stream": None, "after": 0, "entries": [], "open_calls": 0}


def test_reading_the_log_writes_no_request_line_unless_it_is_refused(
    serve_pii: ServePii,
) -> None:
    stream = io.StringIO()
    logger = JsonLogger(stream, service="pii")
    with model() as (upstream, _), serve_pii(upstream, logger=logger) as pii:
        read(pii)
        assert stream.getvalue() == ""
        httpx.post(f"{pii}{RUN_LOG}", json={}, headers=sandbox_service_headers(), timeout=30)

    assert json.loads(stream.getvalue())["status"] == 400
