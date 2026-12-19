"""Tracing: one trace per question, behind a thin interface.

A trace is a root observation with two children: the retrieval (posting ids and scores)
and the model call (model, tokens, cost, latency). Text goes into a trace only in the
pseudonymized form the PII service gives back (:mod:`amp_rag_agent.pii`), next to counts
per entity type; the agent never hands clear text to a :class:`Tracer`.

:class:`LangfuseTracer` sends traces to Langfuse through its Python SDK, on a tracer
provider of its own that exports only the SDK's own spans, so spans of other libraries
(the Anthropic SDK's among them) never reach Langfuse. Tests use
:class:`amp_rag_agent.testing.RecordingTracer`.
"""

import hashlib
from collections.abc import Mapping
from typing import Any, Literal, Protocol, cast

from langfuse import Langfuse, propagate_attributes
from langfuse.span_filter import is_langfuse_span
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter

ObservationKind = Literal["retriever", "generation"]
#: Plain JSON: what may go into a trace.
Json = None | bool | int | float | str | list["Json"] | Mapping[str, "Json"]


class Observation(Protocol):
    """One step of a trace. :meth:`end` records what it did and closes it."""

    def child(self, name: str, kind: ObservationKind, *, model: str | None = None) -> "Observation":
        """A step inside this one, started now."""
        ...

    def end(
        self,
        *,
        input: Json = None,
        output: Json = None,
        metadata: Mapping[str, Json] | None = None,
        usage: Mapping[str, int] | None = None,
        cost: Mapping[str, float] | None = None,
        end_ns: int | None = None,
    ) -> None:
        """Record the step and close it, at ``end_ns`` (nanoseconds since the epoch) or now."""
        ...


class Tracer(Protocol):
    """Starts traces."""

    def start(self, name: str, *, session: str) -> Observation:
        """A new trace for a question in ``session`` (a digest, never the session id)."""
        ...


def session_digest(session: str) -> str:
    """What traces and logs name a session by: a digest, so the id itself is not stored."""
    return hashlib.sha256(session.encode()).hexdigest()[:16]


class _NullObservation:
    def child(self, name: str, kind: ObservationKind, *, model: str | None = None) -> Observation:
        return self

    def end(self, **_: Any) -> None:
        return None


class NullTracer:
    """Traces nothing: for when no Langfuse is configured."""

    def start(self, name: str, *, session: str) -> Observation:
        return _NullObservation()


class _LangfuseObservation:
    def __init__(self, observation: Any, session: str) -> None:
        self._observation = observation
        self._session = session

    def child(self, name: str, kind: ObservationKind, *, model: str | None = None) -> Observation:
        with propagate_attributes(session_id=self._session):
            started = self._observation.start_observation(name=name, as_type=kind, model=model)
        return _LangfuseObservation(started, self._session)

    def end(
        self,
        *,
        input: Json = None,
        output: Json = None,
        metadata: Mapping[str, Json] | None = None,
        usage: Mapping[str, int] | None = None,
        cost: Mapping[str, float] | None = None,
        end_ns: int | None = None,
    ) -> None:
        fields: dict[str, Any] = {"input": input, "output": output}
        if metadata is not None:
            fields["metadata"] = dict(metadata)
        if usage is not None:
            fields["usage_details"] = dict(usage)
        if cost is not None:
            fields["cost_details"] = dict(cost)
        self._observation.update(**fields)
        self._observation.end(end_time=end_ns)


class LangfuseTracer:
    """Traces to Langfuse.

    The client gets a tracer provider of its own (never the global one) and exports only
    spans of the Langfuse SDK. ``span_exporter`` replaces the OTLP exporter to Langfuse
    (tests pass an in-memory one). The SDK keeps one client per public key in a process:
    a second tracer with the same key shares the first one's exporter.
    """

    def __init__(
        self,
        *,
        public_key: str,
        secret_key: str,
        base_url: str,
        span_exporter: SpanExporter | None = None,
        environment: str | None = None,
    ) -> None:
        self._client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=base_url,
            tracer_provider=TracerProvider(),
            should_export_span=is_langfuse_span,
            span_exporter=span_exporter,
            environment=environment,
        )

    def start(self, name: str, *, session: str) -> Observation:
        with propagate_attributes(session_id=session):
            root = cast(Any, self._client).start_observation(name=name, as_type="agent")
        return _LangfuseObservation(root, session)

    def flush(self) -> None:
        self._client.flush()

    def shutdown(self) -> None:
        self._client.shutdown()
