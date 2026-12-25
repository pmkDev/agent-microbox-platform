"""A run's model traffic in Langfuse: the pseudonymized form only.

Read from what the tracer would send: an in-memory exporter takes the place of the OTLP
exporter to Langfuse.
"""

import itertools
import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest
from amp_conformance import serve_asgi
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.langfuse_traces import LangfuseRunTracer
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.testing import Recorder, ServePii, recording
from amp_pii_service.testing.run_log import RUN, Agent, entries, result, text, wait_until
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
