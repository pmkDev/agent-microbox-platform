"""The RAG agent's Prometheus metrics, in a registry of their own.

- ``amp_rag_model_call_seconds{outcome="ok|error"}``: how long a call on the model path
  (PII service, key proxy, model) took, the Anthropic SDK's retries included.
- ``amp_rag_model_call_errors_total{status}``: calls the model path refused or failed,
  by the HTTP status the agent saw (``502`` when it could not reach the PII service).
- ``amp_rag_answers_total{outcome="answered|refused"}``: questions answered with a
  citation, and refusals.

Every series of a fixed label value exists from the start at zero, so a dashboard shows
0 rather than no data. No label carries text of a question, a session or a visitor.
"""

from typing import Literal

from prometheus_client import CollectorRegistry, Counter, Histogram

CallOutcome = Literal["ok", "error"]
AnswerOutcome = Literal["answered", "refused"]

#: Seconds; a mock answers in milliseconds, a real model in seconds, a stuck one times out.
LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)


class RagMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.registry = registry
        self._latency = Histogram(
            "amp_rag_model_call_seconds",
            "Model path calls (PII service, key proxy, model), by outcome.",
            ["outcome"],
            buckets=LATENCY_BUCKETS,
            registry=registry,
        )
        self._errors = Counter(
            "amp_rag_model_call_errors",
            "Model path calls refused or failed, by the HTTP status the agent saw.",
            ["status"],
            registry=registry,
        )
        self._answers = Counter(
            "amp_rag_answers",
            "Questions answered with citations, and refusals.",
            ["outcome"],
            registry=registry,
        )
        for outcome in ("ok", "error"):
            self._latency.labels(outcome=outcome)
        for outcome in ("answered", "refused"):
            self._answers.labels(outcome=outcome)

    def model_call(self, outcome: CallOutcome, seconds: float, status: int | None = None) -> None:
        self._latency.labels(outcome=outcome).observe(seconds)
        if outcome == "error":
            self._errors.labels(status=str(status) if status is not None else "unknown").inc()

    def answer(self, outcome: AnswerOutcome) -> None:
        self._answers.labels(outcome=outcome).inc()
