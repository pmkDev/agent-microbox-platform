"""Sends the traces of runs (:mod:`amp_pii_service.traces`) to Langfuse.

A module of its own, imported only when Langfuse is configured: the live demo's container
runs without it.
"""

from typing import Any

from langfuse import Langfuse, propagate_attributes
from langfuse.span_filter import is_langfuse_span
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter

from amp_pii_service.traces import CallObservation, CallTrace

#: What a Messages API answer counts, and what Langfuse calls it.
_USAGE = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_creation_input_tokens": "cache_creation_input_tokens",
    "cache_read_input_tokens": "cache_read_input_tokens",
}


class _LangfuseCall:
    def __init__(self, observation: Any) -> None:
        self._observation = observation

    def end(self, call: CallTrace, *, end_ns: int) -> None:
        errors = [entry for entry in call.output if entry["type"] == "model_error"]
        usage = {
            name: count
            for reported, name in _USAGE.items()
            if isinstance(count := call.usage.get(reported), int)
        }
        self._observation.update(
            input=call.input,
            output=call.output,
            model=call.model,
            usage_details=usage or None,
            level="ERROR" if errors else None,
        )
        self._observation.end(end_time=end_ns)


class LangfuseRunTracer:
    """Sends to Langfuse, in the background.

    The client gets a tracer provider of its own (never the global one) and exports only
    spans of the Langfuse SDK. ``span_exporter`` replaces the OTLP exporter to Langfuse
    (tests pass an in-memory one).
    """

    def __init__(
        self,
        *,
        public_key: str,
        secret_key: str,
        base_url: str,
        span_exporter: SpanExporter | None = None,
        flush_at: int | None = None,
    ) -> None:
        self._client: Any = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=base_url,
            tracer_provider=TracerProvider(),
            should_export_span=is_langfuse_span,
            span_exporter=span_exporter,
            flush_at=flush_at,
        )

    def start(self, run_id: str, model_call: int) -> CallObservation:
        with propagate_attributes(session_id=run_id, trace_name="run"):
            observation = self._client.start_observation(
                trace_context={"trace_id": Langfuse.create_trace_id(seed=run_id)},
                name="model-call",
                as_type="generation",
                metadata={"model_call": model_call},
            )
        return _LangfuseCall(observation)

    def shutdown(self) -> None:
        self._client.shutdown()
