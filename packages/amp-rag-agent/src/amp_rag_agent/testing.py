"""Test support for the RAG agent (T1): a recording tracer, scripted model replies, an agent
that only notes what it is asked and a Postgres with pgvector for the vector store contract.

Nothing here is used by the agent itself.
"""

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from amp_pii_service.testing import Recorder
from prometheus_client import CollectorRegistry

from amp_rag_agent.agent import Answer
from amp_rag_agent.tracing import Json, Observation, ObservationKind


@dataclass
class AskedAgent:
    """In place of the agent behind ``POST /ask``: notes each question and refuses it. What
    reaches it would have cost a model call."""

    asked: list[str] = field(default_factory=lambda: [])

    async def ask(self, question: str, *, session: str, visitor: str | None = None) -> Answer:
        self.asked.append(question)
        return Answer(
            answer="no",
            citations=(),
            refused=True,
            refusal_reason=None,
            retrieved=(),
            proposed_citations=0,
            rejected_citations=0,
        )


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
    """The agent's and PII service's URLs, what the PII service and the mock got, the
    traces, and the agent's metrics registry."""

    url: str
    pii_url: str
    model_received: Recorder
    pii_received: Recorder
    tracer: RecordingTracer
    metrics: CollectorRegistry


#: ``serve_platform(fixtures, *, reply=None, tracer=None, upstream=None, limiter=None)``: a context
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


#: A Postgres with pgvector to test against, as a DSN; CI sets it to its service container.
PGVECTOR_DSN_VARIABLE = "AMP_TEST_PGVECTOR_DSN"
#: Set to ``1`` where the pgvector tests must run (CI): no Postgres is then a failure.
REQUIRE_PGVECTOR_VARIABLE = "AMP_REQUIRE_PGVECTOR"
#: The workflow whose python job pins the pgvector image by digest (one pin, Renovate's).
CI_WORKFLOW = Path(__file__).resolve().parents[4] / ".github" / "workflows" / "ci.yml"
_PGVECTOR_IMAGE = re.compile(r"image:\s*(pgvector/pgvector:\S+@sha256:[0-9a-f]{64})")
_DUMMY_PASSWORD = "dummy-secret-0000"  # noqa: S105


def pgvector_image() -> str:
    """The pgvector image of CI's service container, by tag and digest."""
    found = _PGVECTOR_IMAGE.search(CI_WORKFLOW.read_text(encoding="utf-8"))
    if found is None:
        raise RuntimeError(f"{CI_WORKFLOW}: no pgvector/pgvector image pinned by digest")
    return found.group(1)


@contextmanager
def pgvector_dsn(environment: Mapping[str, str] = os.environ) -> Generator[str]:
    """A DSN of a Postgres with pgvector, for as long as the context lasts.

    :data:`PGVECTOR_DSN_VARIABLE` if set; otherwise the pinned image, started with Docker
    and removed afterwards. Without either the pgvector tests are skipped, unless
    :data:`REQUIRE_PGVECTOR_VARIABLE` is ``1``: then they fail.
    """
    configured = environment.get(PGVECTOR_DSN_VARIABLE)
    if configured:
        yield configured
        return
    docker = shutil.which("docker")
    available = docker is not None and _run(docker, "info").returncode == 0
    if docker is None or not available:
        reason = f"no Docker daemon and no {PGVECTOR_DSN_VARIABLE} for the pgvector tests"
        if environment.get(REQUIRE_PGVECTOR_VARIABLE) == "1":
            pytest.fail(f"{reason}, and {REQUIRE_PGVECTOR_VARIABLE}=1 requires them")
        pytest.skip(reason)
    started = _run(
        docker, "run", "--detach", "--rm", "--publish", "127.0.0.1::5432",
        "--env", "POSTGRES_USER=amp", "--env", f"POSTGRES_PASSWORD={_DUMMY_PASSWORD}",
        "--env", "POSTGRES_DB=amp", pgvector_image(),
    )  # fmt: skip
    if started.returncode != 0:
        pytest.fail(f"cannot start {pgvector_image()}: {started.stderr.strip()}")
    container = started.stdout.strip()
    try:
        port = _run(docker, "port", container, "5432/tcp").stdout.split(":")[-1].strip()
        _wait_for_postgres(docker, container)
        yield f"postgresql://amp:{_DUMMY_PASSWORD}@127.0.0.1:{port}/amp"
    finally:
        _run(docker, "rm", "--force", container)


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=300)  # noqa: S603


def _wait_for_postgres(docker: str, container: str, timeout: float = 90.0) -> None:
    # Over TCP: while the image initializes the database, Postgres listens on its socket only.
    deadline = time.monotonic() + timeout
    while _run(docker, "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "amp").returncode:
        if time.monotonic() > deadline:
            pytest.fail(f"{pgvector_image()} did not become ready in {timeout:.0f} s")
        time.sleep(0.5)
