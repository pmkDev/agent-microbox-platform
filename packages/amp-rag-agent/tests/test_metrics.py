"""The RAG agent's metrics: model-path latency and errors, and answers by outcome.

Prometheus scrapes them (spec, Monitoring) for the Grafana dashboard. The model is the
mock and the PII service between them is the real one, as in ``test_ask``.
"""

import httpx
from amp_mock_model import Fixture
from amp_rag_agent.metrics import RagMetrics
from amp_rag_agent.testing import ServePlatform, answer_tool
from prometheus_client import CollectorRegistry

QUESTION = "Wie viel verdient man als Data Engineer bei Blauwalden Analytics in Haselbrück?"
SALARY = "Vergütung: 77–90 Tsd. € p. a."  # noqa: RUF001 - the corpus writes an en dash


def ask(url: str, question: str = QUESTION) -> httpx.Response:
    return httpx.post(f"{url}/ask", json={"question": question, "session": "chat-1"}, timeout=60)


def sample(registry: CollectorRegistry, name: str, **labels: str) -> float | None:
    return registry.get_sample_value(name, labels)


def test_every_series_exists_before_the_first_question() -> None:
    registry = CollectorRegistry()
    RagMetrics(registry)

    for outcome in ("ok", "error"):
        assert sample(registry, "amp_rag_model_call_seconds_count", outcome=outcome) == 0.0
    for outcome in ("answered", "refused"):
        assert sample(registry, "amp_rag_answers_total", outcome=outcome) == 0.0


def test_an_answered_question_records_one_model_call_and_its_latency(
    serve_platform: ServePlatform,
) -> None:
    reply = answer_tool("77.000 bis 90.000 € im Jahr.", [("de-021", SALARY)])
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        assert ask(platform.url).status_code == 200
    registry = platform.metrics

    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="ok") == 1.0
    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="error") == 0.0
    seconds = sample(registry, "amp_rag_model_call_seconds_sum", outcome="ok")
    assert seconds is not None
    assert 0.0 < seconds < 60.0
    assert sample(registry, "amp_rag_answers_total", outcome="answered") == 1.0
    assert sample(registry, "amp_rag_answers_total", outcome="refused") == 0.0


def test_a_refusal_counts_as_a_refused_answer_not_as_an_error(
    serve_platform: ServePlatform,
) -> None:
    reply = answer_tool("Dazu habe ich nichts.", [], refused=True)
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        assert ask(platform.url).status_code == 200
    registry = platform.metrics

    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="ok") == 1.0
    assert sample(registry, "amp_rag_answers_total", outcome="refused") == 1.0
    assert sample(registry, "amp_rag_answers_total", outcome="answered") == 0.0


def test_a_failing_model_path_records_an_error_by_status(serve_platform: ServePlatform) -> None:
    with serve_platform(upstream="http://127.0.0.1:9") as platform:  # nothing listens there
        assert ask(platform.url).status_code == 502
    registry = platform.metrics

    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="error") == 1.0
    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="ok") == 0.0
    errors = [
        s
        for metric in registry.collect()
        if metric.name == "amp_rag_model_call_errors"
        for s in metric.samples
        if s.name == "amp_rag_model_call_errors_total"
    ]
    assert [(s.labels, s.value) for s in errors] == [({"status": "502"}, 1.0)]
    assert sample(registry, "amp_rag_answers_total", outcome="answered") == 0.0


def test_a_malformed_request_reaches_no_metric(serve_platform: ServePlatform) -> None:
    with serve_platform() as platform:
        assert httpx.post(f"{platform.url}/ask", json={}).status_code == 400
    registry = platform.metrics

    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="ok") == 0.0
    assert sample(registry, "amp_rag_model_call_seconds_count", outcome="error") == 0.0
