"""A run's model traffic in Langfuse: the pseudonymized form only.

Read from what the tracer would send: an in-memory exporter takes the place of the OTLP
exporter to Langfuse.
"""

import itertools
import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast

import httpx
import pytest
from amp_conformance import serve_asgi
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.app import PROCESS_RECORDS
from amp_pii_service.detection import Finding
from amp_pii_service.langfuse_traces import LangfuseRunTracer
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.testing import Recorder, ServePii, forwarder_headers, recording
from amp_pii_service.testing.run_log import (
    RUN,
    Agent,
    bash,
    entries,
    model,
    result,
    text,
    wait_until,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

PLANTED = ("Erika Mustermann", "erika.mustermann@example.com", "+49 30 12345678")
STREAMED = pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
KEYS = itertools.count()


class Traced:
    """What was sent to Langfuse."""

    def __init__(self, exporter: InMemorySpanExporter) -> None:
        self._exporter = exporter

    def calls(self, count: int) -> list[dict[str, Any]]:
        """The spans' attributes, once ``count`` model calls have arrived."""
        assert wait_until(lambda: len(self._exporter.get_finished_spans()) >= count)
        spans = self._exporter.get_finished_spans()
        assert len(spans) == count
        return [
            {**(span.attributes or {}), "trace_id": span.context.trace_id if span.context else 0}
            for span in spans
        ]


@contextmanager
def tracing() -> Generator[tuple[LangfuseRunTracer, Traced]]:
    exporter = InMemorySpanExporter()
    tracer = LangfuseRunTracer(
        public_key=f"pk-lf-run-traces-{next(KEYS)}",  # the SDK keeps one client per key
        secret_key="dummy-secret-0000",  # noqa: S106
        base_url="http://127.0.0.1:9",
        span_exporter=exporter,
        flush_at=1,
    )
    try:
        yield tracer, Traced(exporter)
    finally:
        tracer.shutdown()


@STREAMED
def test_langfuse_gets_only_the_pseudonymized_form_of_what_the_log_holds_in_clear(
    stream: bool, serve_pii: ServePii
) -> None:
    """Planted in every place the agent and the model can put a value: what the agent
    says, a tool's result, a tool call's id, the history it claims, and an answer in which
    the model repeats pseudonyms and makes up a person of its own."""
    received = Recorder()

    def reply(body: dict[str, Any]) -> list[dict[str, Any]]:
        seen = PATTERN.findall(json.dumps(body["messages"][-1]))
        pseudonyms = [m.group(0) for m in PATTERN.finditer(json.dumps(body["messages"][-1]))]
        assert len(seen) >= 1
        return [
            text(f"Write to {pseudonyms[0]}, or ask Jonas Weber in Hamburg."),
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "mail",
                "input": {"to": pseudonyms[-1], "from": "jonas.weber@example.com"},
            },
        ]

    mock = create_mock_app(fixtures=[], reply=reply)
    with (
        serve_asgi(recording(mock, received)) as upstream,
        tracing() as (tracer, traced),
        serve_pii(upstream, run_tracer=tracer) as pii,
    ):
        agent = Agent(pii, stream=stream)
        agent.call(text("I am Erika Mustermann, mail erika.mustermann@example.com."))
        agent.messages[-1]["content"] = [
            {"type": "thinking", "thinking": "She is Erika Mustermann.", "signature": "s"}
        ]
        agent.call(
            result("toolu_erika.mustermann@example.com", "Erika Mustermann: +49 30 12345678")
        )
        calls = traced.calls(2)
        logged = json.dumps(entries(pii), ensure_ascii=False)

    sent = json.dumps(calls, ensure_ascii=False)
    for value in PLANTED:
        assert value in logged, value
        assert value not in sent, value
    for made_up in ("Jonas Weber", "jonas.weber@example.com"):
        assert made_up in logged
        assert made_up not in sent
    # It is the model's view, not an empty trace: the pseudonyms the model got are there.
    [first, *_] = [m.group(0) for m in PATTERN.finditer(json.dumps(received.bodies[0]))]
    assert f"I am {first}, mail " in sent
    assert "Write to " in sent
    assert '\\"tool\\": \\"mail\\"' in sent or '\\"tool\\":\\"mail\\"' in sent


_THINKING = {"type": "thinking", "signature": "s"}


@pytest.mark.parametrize(
    "content",
    [
        pytest.param([{**_THINKING, "thinking": "PLANTED"}], id="thinking-in-a-user-turn"),
        pytest.param(
            [{**_THINKING, "thinking": "So:\nPLANTED"}], id="thinking-after-an-escaped-line-break"
        ),
        pytest.param(
            [result("toolu_1", [{**_THINKING, "thinking": "PLANTED"}])], id="thinking-in-a-result"
        ),
        pytest.param({"note": "PLANTED"}, id="an-object-as-content"),
        pytest.param([text("Hi."), {"type": "text", "text": {"PLANTED": 1}}], id="an-object-key"),
        pytest.param(None, id="a-turn-that-is-a-string"),
    ],
)
def test_what_reaches_the_model_unscanned_does_not_reach_langfuse(
    content: Any, serve_pii: ServePii
) -> None:
    """The box decides what it sends: also shapes that the PII service passes on as they are,
    and those that the model API then refuses."""
    planted = f"She is {PLANTED[0]}, mail {PLANTED[1]}, phone {PLANTED[2]}."

    def planting(value: Any) -> Any:
        return json.loads(json.dumps(value).replace("PLANTED", planted))

    mock = create_mock_app(fixtures=[], reply=lambda _: [text("Ok.")])
    with (
        serve_asgi(mock) as upstream,
        tracing() as (tracer, traced),
        serve_pii(upstream, run_tracer=tracer) as pii,
    ):
        agent = Agent(pii)
        turn = planted if content is None else {"role": "user", "content": planting(content)}
        agent.messages = [{"role": "user", "content": "Hello."}, cast(Any, turn)]
        agent.send()
        [call] = traced.calls(1)
        logged = json.dumps(entries(pii), ensure_ascii=False)

    sent = json.dumps(call, ensure_ascii=False)
    for value in PLANTED:
        assert value not in sent, value
        assert value in logged, value
    assert "Hello." in sent


def test_a_tool_call_that_was_cut_off_is_not_in_langfuse_as_it_came(serve_pii: ServePii) -> None:
    """Its input is a piece of JSON then, in which no name is found after an escape."""
    piece = '{"note": "So:\\nErika Mustermann'
    delta = {"type": "input_json_delta", "partial_json": piece}
    events: list[dict[str, Any]] = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "note", "input": {}},
        },
        {"type": "content_block_delta", "index": 0, "delta": delta},
    ]

    async def breaking_off(scope: Any, receive: Any, send: Any) -> None:
        headers = [(b"content-type", b"text/event-stream")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        await send({"type": "http.response.body", "body": body.encode()})

    with (
        serve_asgi(breaking_off) as upstream,
        tracing() as (tracer, traced),
        serve_pii(upstream, run_tracer=tracer) as pii,
    ):
        agent = Agent(pii, stream=True)
        agent.messages = [{"role": "user", "content": "Go."}]
        agent.send()
        [call] = traced.calls(1)
        [logged] = entries(pii, "tool_call")

    assert logged["input"] == piece
    assert "toolu_1" in json.dumps(call)
    assert "Mustermann" not in json.dumps(call)


def test_tracing_a_run_changes_nothing_of_what_the_model_gets(serve_pii: ServePii) -> None:
    """What is found only in a trace gets no pseudonym in the run."""

    class OnlyAlone:
        """Takes a word for a name if there is nothing else in the text."""

        def detect(self, text: str) -> list[Finding]:
            return [Finding(0, 4, "PERSON", "en", 1.0)] if text == "mail" else []

    call: dict[str, Any] = {"type": "tool_use", "id": "toolu_1", "name": "mail", "input": {}}
    script = iter(([call], [text("Ok.")]))
    received = Recorder()
    mock = create_mock_app(fixtures=[], reply=lambda _: next(script))
    with (
        serve_asgi(recording(mock, received)) as upstream,
        tracing() as (tracer, traced),
        serve_pii(upstream, run_tracer=tracer, detector=OnlyAlone()) as pii,
    ):
        agent = Agent(pii)
        agent.call(text("Go."))
        [first] = traced.calls(1)
        agent.call(result("toolu_1", "The mail is sent."))

    assert "[[PERSON_" in json.dumps(first)
    assert received.bodies[1]["messages"][-1]["content"][0]["content"] == "The mail is sent."


def test_a_runs_calls_are_one_trace_and_carry_no_key(serve_pii: ServePii) -> None:
    mock = create_mock_app(fixtures=[], reply=lambda _: [text("Ok.")])
    with (
        serve_asgi(mock) as upstream,
        tracing() as (tracer, traced),
        serve_pii(upstream, run_tracer=tracer) as pii,
    ):
        agent = Agent(pii)
        agent.call(text("My key is sk-ant-api03-canary-not-a-real-key-0000"))
        agent.call(text("Go on."))
        Agent(pii, run="20261225T093005Z-ffffffffffffffff").call(text("Hello."))
        calls = traced.calls(3)

    of_run = [call for call in calls if call["session.id"] == RUN]
    assert len(of_run) == 2
    assert len({call["trace_id"] for call in of_run}) == 1
    assert len({call["trace_id"] for call in calls}) == 2
    assert "sk-ant" not in json.dumps(calls)
    assert "[REDACTED]" in json.dumps(calls)


def test_a_run_goes_on_and_is_logged_while_langfuse_is_unreachable(serve_pii: ServePii) -> None:
    tracer = LangfuseRunTracer(
        public_key="pk-lf-run-traces-unreachable",
        secret_key="dummy-secret-0000",  # noqa: S106
        base_url="http://127.0.0.1:9",
    )
    mock = create_mock_app(fixtures=[], reply=lambda _: [text("Ok.")])
    try:
        with serve_asgi(mock) as upstream, serve_pii(upstream, run_tracer=tracer) as pii:
            agent = Agent(pii)
            agent.call(text("One."))
            agent.call(text("Two."))
            logged = entries(pii, "user_message")
    finally:
        tracer.shutdown()

    assert [e["text"] for e in logged] == ["One.", "Two."]


def test_command_lines_are_in_the_log_and_never_sent_to_langfuse(serve_pii: ServePii) -> None:
    """The tool call's command goes there as the model gave it, pseudonymized; what the
    process recorder saw does not, whether reported before, between or after model calls."""
    script = ([bash("toolu_1", "make test")], [text("Done.")])

    def report(pii: str, seq: int, command: str) -> None:
        record = {
            **{"type": "start", "seq": seq, "time_ms": 1798061076183, "parent": 0},
            **{"replaced": False, "exe": f"/usr/bin/{command}", "argv": [command, PLANTED[1]]},
            "argv_truncated": False,
        }
        answer = httpx.post(
            f"{pii}{PROCESS_RECORDS}", json={"records": [record]}, headers=forwarder_headers(RUN)
        )
        assert answer.status_code == 204

    with (
        model(*script) as (upstream, received),
        tracing() as (tracer, traced),
        serve_pii(upstream, run_tracer=tracer) as pii,
    ):
        agent = Agent(pii)
        report(pii, 1, "before-0000")
        agent.call(text("Test it."))
        report(pii, 2, "between-0000")
        agent.call(result("toolu_1", "ok"))
        report(pii, 3, "after-0000")
        calls = traced.calls(2)
        logged = json.dumps(entries(pii))

    sent = json.dumps(calls)
    assert "make test" in sent
    for seen_by_the_recorder in ("before-0000", "between-0000", "after-0000", "process_start"):
        assert seen_by_the_recorder in logged
        assert seen_by_the_recorder not in sent
        assert seen_by_the_recorder not in received.text()
    assert PLANTED[1] not in sent
