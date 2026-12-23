"""Traces: one per question, with retrieval, model call, tokens, latency and cost, and
never a value the model did not see in clear text.

The Langfuse tracer is checked by what its spans hold when they leave for Langfuse: an
in-memory exporter takes the place of the OTLP exporter, so the test reads exactly what
would be sent.
"""

import asyncio
import json
import re
from typing import Any

import httpx
import pytest
from amp_conformance import serve_asgi
from amp_corpus import load_postings
from amp_mock_model import Fixture
from amp_pii_service.testing import RAG_AGENT_TOKEN
from amp_rag_agent.agent import RagAgent
from amp_rag_agent.model import ModelClient
from amp_rag_agent.pii import PiiTraceClient
from amp_rag_agent.retrieval import Retriever
from amp_rag_agent.testing import RecordingTracer, ServePlatform, answer_tool
from amp_rag_agent.tracing import LangfuseTracer, session_digest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

PSEUDONYM = re.compile(r"\[\[[A-Z][A-Z_]*_[a-z0-9]{6}\]\]")
PLANTED = ("Erika Mustermann", "erika.mustermann@example.com", "+49 30 12345678")
QUESTION = (
    "I am Erika Mustermann (erika.mustermann@example.com, +49 30 12345678). Who is the "
    "contact for the Data Engineer job at Blauwalden Analytics in Haselbrück?"
)


def ask(url: str, question: str, session: str) -> dict[str, Any]:
    answer = httpx.post(f"{url}/ask", json={"question": question, "session": session}, timeout=60)
    assert answer.status_code == 200, answer.text
    return answer.json()


def reply_naming_the_contact(body: dict[str, Any]) -> list[dict[str, Any]]:
    """A model that repeats who asked and quotes the first posting's e-mail line.

    It only ever sees pseudonyms, so that is what it writes; the PII service puts the
    values back in its answer.
    """
    asked = PSEUDONYM.findall(body["messages"][-1]["content"])
    first = body["system"][1]["text"]
    posting_id = re.search(r'<posting id="([^"]+)">', first).group(1)  # type: ignore[union-attr]
    email_line = next(line for line in first.splitlines() if line.startswith("E-Mail:"))
    contact = PSEUDONYM.findall(email_line)[0]
    return answer_tool(f"Hello {asked[0]}: write to {contact}.", [(posting_id, email_line)])


def test_traces_hold_no_clear_text_pii(serve_platform: ServePlatform) -> None:
    with serve_platform(reply=reply_naming_the_contact) as platform:
        answer = ask(platform.url, QUESTION, "chat-pii-0001")

    # The user gets the values back...
    assert answer["refused"] is False
    assert answer["answer"] == "Hello Erika Mustermann: write to m.brenner@blauwalden.example.com."
    assert answer["citations"][0]["quote"] == "E-Mail: m.brenner@blauwalden.example.com"
    # ...while the trace holds the pseudonyms the model saw, and counts per entity type.
    traced = platform.tracer.text()
    for value in PLANTED:
        assert value not in traced
    model_saw = platform.model_received.text()
    postings = {p.id: p for p in load_postings()}
    retrieved = [h["id"] for h in trace_json(platform)["children"][0]["output"]["postings"]]
    for posting_id in retrieved:
        for label in postings[posting_id].pii:
            if label.value not in model_saw:  # what the PII service pseudonymized
                assert label.value not in traced, label
    assert "m.brenner@blauwalden.example.com" not in traced
    root = trace_json(platform)
    assert PSEUDONYM.fullmatch(root["output"]["answer"].split()[1].rstrip(":"))
    assert root["metadata"]["pii"]["PERSON"] >= 1
    assert root["metadata"]["pii"]["EMAIL_ADDRESS"] >= 2
    assert root["metadata"]["pii_unavailable"] is False


def test_a_question_is_answered_while_langfuse_refuses_its_trace(
    serve_platform: ServePlatform,
) -> None:
    """Langfuse answers an upload with an error when its stores refuse writes (a full
    disk, a quota). The SDK sends in the background, so the question is not affected."""
    uploads: list[str] = []

    async def refusing(scope: Any, receive: Any, send: Any) -> None:
        uploads.append(scope["path"])
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    with serve_asgi(refusing) as langfuse:
        tracer = LangfuseTracer(
            public_key="pk-lf-refusing",
            secret_key="dummy-secret-0000",  # noqa: S106
            base_url=langfuse,
        )
        try:
            with serve_platform(reply=reply_naming_the_contact, tracer=tracer) as platform:
                first = ask(platform.url, QUESTION, "chat-full-0001")
                tracer.flush()
                second = ask(platform.url, QUESTION, "chat-full-0002")
        finally:
            tracer.shutdown()

    assert any(path.endswith("/traces") for path in uploads), uploads
    assert first["refused"] is second["refused"] is False


def test_the_trace_names_the_pseudonyms_the_model_saw(serve_platform: ServePlatform) -> None:
    with serve_platform(reply=reply_naming_the_contact) as platform:
        ask(platform.url, QUESTION, "chat-pii-0002")

    question_seen = platform.model_received.bodies[0]["messages"][0]["content"]
    assert trace_json(platform)["input"]["question"] == question_seen


def trace_json(platform: Any) -> dict[str, Any]:
    (trace,) = json.loads(platform.tracer.text())
    return trace


def test_one_trace_per_question_with_retrieval_model_call_tokens_and_cost(
    serve_platform: ServePlatform,
) -> None:
    question = "Welche Stelle hat die Kennziffer 2026-3245?"
    reply = answer_tool("Data Engineer (m/w/d).", [("de-021", "Kennziffer: 2026-3245")])
    with serve_platform([Fixture(when=question, content=reply)]) as platform:
        ask(platform.url, question, "chat-trace-0001")
        ask(platform.url, question, "chat-trace-0002")

    assert len(platform.tracer.traces) == 2
    (first_session, _), (second_session, _) = platform.tracer.traces
    assert first_session != second_session
    assert "chat-trace-0001" not in platform.tracer.text()  # a digest names the session
    trace = json.loads(platform.tracer.text())[0]
    retrieval, call = trace["children"]
    assert retrieval["kind"] == "retriever"
    assert retrieval["output"]["postings"][0]["id"] == "de-021"
    assert len(retrieval["output"]["postings"]) == 5
    assert call["kind"] == "generation"
    assert call["model"] == "claude-haiku-5-5"
    assert call["usage"]["input"] > 0
    assert call["usage"]["output"] > 0
    assert call["cost"]["total"] > 0
    assert call["metadata"]["latency_ms"] > 0
    assert call["output"] == {
        "answer": "Data Engineer (m/w/d).",
        "refused": False,
        "citations": [{"posting_id": "de-021", "quote": "Kennziffer: 2026-3245"}],
    }
    assert trace["metadata"]["refusal_reason"] is None


def test_when_the_pii_service_cannot_pseudonymize_a_trace_gets_no_text(
    serve_platform: ServePlatform, retriever: Retriever
) -> None:
    def refuse(body: dict[str, Any]) -> list[dict[str, Any]]:
        return answer_tool("Erika Mustermann, the postings do not say.", [], refused=True)

    tracer = RecordingTracer()
    with serve_platform(reply=refuse) as platform:
        token = lambda: RAG_AGENT_TOKEN  # noqa: E731
        agent = RagAgent(
            retriever=retriever,
            model=ModelClient(platform.pii_url, token=token, model="claude-haiku-5-5"),
            pii=PiiTraceClient("http://127.0.0.1:9", token=token),  # nothing listens there
            tracer=tracer,
        )
        answer = asyncio.run(agent.ask(QUESTION, session="chat-pii-0003"))

    assert answer.refused is True
    traced = tracer.text()
    for value in PLANTED:
        assert value not in traced
    (trace,) = json.loads(traced)
    assert trace["input"] == {"question": None}
    assert trace["output"]["answer"] is None
    assert trace["metadata"]["pii_unavailable"] is True


#: Spans of other libraries end up here if the agent lets them out.
GLOBAL_SPANS = InMemorySpanExporter()


@pytest.fixture(scope="module")
def global_tracer_provider() -> None:
    """A global tracer provider, as an instrumented process would have (set once)."""
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(GLOBAL_SPANS))
    trace.set_tracer_provider(provider)


def attributes(span: ReadableSpan) -> dict[str, Any]:
    return dict(span.attributes or {})


@pytest.mark.usefixtures("global_tracer_provider")
def test_langfuse_gets_one_trace_with_pseudonyms_only(
    serve_platform: ServePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even when told to record content, the Anthropic SDK records no spans at all.
    monkeypatch.setenv("ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE", "content")
    exported = InMemorySpanExporter()
    tracer = LangfuseTracer(
        public_key="pk-lf-dummy-traces-0000",  # one Langfuse client per key
        secret_key="sk-lf-dummy-0000",  # noqa: S106 - a dummy
        base_url="http://127.0.0.1:9",
        span_exporter=exported,
    )
    with serve_platform(reply=reply_naming_the_contact, tracer=tracer) as platform:
        answer = httpx.post(
            f"{platform.url}/ask",
            json={"question": QUESTION, "session": "chat-langfuse-01"},
            timeout=60,
        )
    tracer.flush()

    assert answer.status_code == 200
    assert "Erika Mustermann" in answer.text
    spans = exported.get_finished_spans()
    assert sorted(s.name for s in spans) == ["model", "rag-question", "retrieval"]
    contexts = [s.context for s in spans]
    assert None not in contexts
    assert len({c.trace_id for c in contexts if c is not None}) == 1
    by_name = {s.name: s for s in spans}
    root = by_name["rag-question"].context
    assert root is not None
    assert by_name["model"].parent is not None
    assert by_name["model"].parent.span_id == root.span_id
    assert by_name["retrieval"].parent is not None
    assert by_name["retrieval"].parent.span_id == root.span_id
    everything = repr([attributes(s) for s in spans])
    for value in (*PLANTED, "m.brenner@blauwalden.example.com", "chat-langfuse-01"):
        assert value not in everything
    assert "[[PERSON_" in everything
    model = attributes(by_name["model"])
    assert model["langfuse.observation.type"] == "generation"
    assert model["langfuse.observation.model.name"] == "claude-haiku-5-5"
    assert "input" in model["langfuse.observation.usage_details"]
    assert "total" in model["langfuse.observation.cost_details"]
    assert attributes(by_name["rag-question"])["session.id"] == session_digest("chat-langfuse-01")
    assert not [s for s in GLOBAL_SPANS.get_finished_spans() if "anthropic" in repr(s.attributes)]
    tracer.shutdown()
