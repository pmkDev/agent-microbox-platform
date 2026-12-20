"""The RAG agent over HTTP, in front of the real PII service and a scripted mock model.

The PII service runs with the deployed detector (the pinned spaCy models) and the
RAG agent's dummy service-account token. The mock model is given the replies a test
needs; what it received is read from its own record.
"""

from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from amp_common.limits import Limiter
from amp_conformance import serve_asgi
from amp_corpus import load_postings
from amp_mock_model import Fixture
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.models import default_models_dir, install
from amp_pii_service.testing import RAG_AGENT_TOKEN, Recorder, recording, static_verifier
from amp_rag_agent.agent import RagAgent
from amp_rag_agent.app import create_app
from amp_rag_agent.metrics import RagMetrics
from amp_rag_agent.retrieval import Retriever
from amp_rag_agent.testing import Platform, RecordingTracer, ServePlatform, pgvector_dsn
from amp_rag_agent.tracing import Tracer
from prometheus_client import CollectorRegistry

REPOSITORY = Path(__file__).resolve().parents[3]
MODEL = "claude-haiku-5-5"


@pytest.fixture(scope="session")
def detector() -> Detector:
    models_dir = default_models_dir()
    install(models_dir)
    return PresidioDetector(models_dir)


@pytest.fixture(scope="session")
def pgvector() -> Iterator[str]:
    """The DSN of a Postgres with pgvector (see ``amp_rag_agent.testing.pgvector_dsn``)."""
    with pgvector_dsn() as dsn:
        yield dsn


@pytest.fixture(scope="session")
def retriever() -> Retriever:
    return Retriever.over(load_postings())


@pytest.fixture
def serve_platform(detector: Detector, retriever: Retriever) -> ServePlatform:
    @contextmanager
    def serve(
        fixtures: list[Fixture] | None = None,
        *,
        reply: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
        tracer: Tracer | None = None,
        upstream: str | None = None,
        limiter: Limiter | None = None,
    ) -> Generator[Platform]:
        received = Recorder()
        pii_received = Recorder()
        mock = recording(create_mock_app(fixtures or [], reply=reply), received)
        recorder = RecordingTracer()
        registry = CollectorRegistry()
        with serve_asgi(mock) as mock_url:
            pii = recording(
                create_pii_app(
                    upstream_url=upstream or mock_url,
                    detector=detector,
                    store=InMemoryMappingStore(ttl_seconds=3600),
                    verifier=static_verifier(),
                ),
                pii_received,
            )
            with serve_asgi(pii) as pii_url:
                agent = RagAgent.through_pii_service(
                    pii_url,
                    token=lambda: RAG_AGENT_TOKEN,
                    retriever=retriever,
                    tracer=tracer if tracer is not None else recorder,
                    model=MODEL,
                    metrics=RagMetrics(registry),
                )
                with serve_asgi(create_app(agent, limiter=limiter)) as url:
                    yield Platform(url, pii_url, received, pii_received, recorder, registry)

    return serve


@pytest.fixture
def platform(serve_platform: ServePlatform) -> Iterator[Platform]:
    with serve_platform() as running:
        yield running
