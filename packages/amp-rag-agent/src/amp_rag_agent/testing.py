"""Test support for the RAG agent (T1): a recording tracer and scripted model replies.

Nothing here is used by the agent itself.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from amp_pii_service.testing import Recorder

from amp_rag_agent.tracing import Json, Observation, ObservationKind


@dataclass
class RecordedObservation:
    """One observation as the agent reported it."""

    name: str
    kind: str
    model: str | None = None
    fields: dict[str, Any] = field(default_factory=lambda: {})
    children: list["RecordedObservation"] = field(default_factory=lambda: [])
    ended: bool = False

    def child(self, name: str, kind: ObservationKind, *, model: str | None = None) -> Observation:
        started = RecordedObservation(name, kind, model)
        self.children.append(started)
        return started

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
        self.fields = {
            "input": input,
            "output": output,
            "metadata": None if metadata is None else dict(metadata),
            "usage": None if usage is None else dict(usage),
            "cost": None if cost is None else dict(cost),
            "end_ns": end_ns,
        }
        self.ended = True

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "model": self.model,
            **self.fields,
            "children": [c.as_json() for c in self.children],
        }


@dataclass
class RecordingTracer:
    """Keeps every trace in memory, with the session digest it was started for."""

    traces: list[tuple[str, RecordedObservation]] = field(default_factory=lambda: [])

    def start(self, name: str, *, session: str) -> Observation:
        root = RecordedObservation(name, "agent")
        self.traces.append((session, root))
        return root

    def text(self) -> str:
        """Everything traced, as one string to search for planted values."""
        return json.dumps(
            [{"session": s, **root.as_json()} for s, root in self.traces], ensure_ascii=False
        )


@dataclass
class Platform:
    """The agent's and PII service's URLs, what the PII service and the mock got, the traces."""

    url: str
    pii_url: str
    model_received: Recorder
    pii_received: Recorder
    tracer: RecordingTracer


#: ``serve_platform(fixtures, *, reply=None, tracer=None, upstream=None)``: a context
#: manager that serves the RAG agent, the PII service and the mock model, yielding a
#: :class:`Platform`.
ServePlatform = Callable[..., Any]


def answer_tool(
    answer: str,
    citations: list[tuple[str, str]],
    *,
    refused: bool = False,
    tool_id: str = "toolu_mock_rag_0001",
) -> list[dict[str, Any]]:
    """A model reply that calls ``submit_answer``, as the RAG agent asks it to."""
    return [
        {
            "type": "tool_use",
            "id": tool_id,
            "name": "submit_answer",
            "input": {
                "answer": answer,
                "citations": [{"posting_id": p, "quote": q} for p, q in citations],
                "refused": refused,
            },
        }
    ]
