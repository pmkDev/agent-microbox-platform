"""``amp-rag-agent``: configuration from arguments and the environment."""

import gzip
import traceback
from pathlib import Path

import pytest
from amp_corpus import dumps, load_postings
from amp_rag_agent.pgvector import PgVectorStore
from amp_rag_agent.retrieval import InMemoryVectorStore
from amp_rag_agent.server import PGVECTOR_DSN_VARIABLE, build, tracer_from, vector_store_from
from amp_rag_agent.tracing import LangfuseTracer, NullTracer
from prometheus_client import CollectorRegistry


def test_the_pii_service_and_the_token_file_are_required() -> None:
    with pytest.raises(SystemExit):
        build(["--token-file", "/var/run/secrets/token"], {})
    with pytest.raises(SystemExit):
        build(["--pii-service", "http://pii:8080"], {})


def test_the_pii_service_must_be_an_http_url(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("dummy-rag-agent-token-0000\n")
    with pytest.raises(ValueError, match="PII service URL"):
        build(["--pii-service", "pii:8080", "--token-file", str(token)], {})


def test_traces_go_to_langfuse_only_when_it_is_configured() -> None:
    configured = {
        "LANGFUSE_PUBLIC_KEY": "pk-lf-dummy-server-0000",
        "LANGFUSE_SECRET_KEY": "sk-lf-dummy-0000",
        "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
    }
    langfuse = tracer_from(configured)
    assert isinstance(langfuse, LangfuseTracer)
    langfuse.shutdown()
    assert isinstance(tracer_from({**configured, "LANGFUSE_SECRET_KEY": ""}), NullTracer)
    assert isinstance(tracer_from({}), NullTracer)


def test_the_vector_store_is_pgvector_only_when_a_dsn_is_configured(pgvector: str) -> None:
    configured = vector_store_from({PGVECTOR_DSN_VARIABLE: pgvector}, 1024)
    assert isinstance(configured, PgVectorStore)
    configured.close()
    assert isinstance(vector_store_from({PGVECTOR_DSN_VARIABLE: ""}, 1024), InMemoryVectorStore)
    assert isinstance(vector_store_from({}, 1024), InMemoryVectorStore)


def test_the_agent_on_pgvector_ingests_the_corpus_at_start(pgvector: str, tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("dummy-rag-agent-token-0000\n")

    build(
        ["--pii-service", "http://pii:8080", "--token-file", str(token)],
        {PGVECTOR_DSN_VARIABLE: pgvector},
    )

    store = PgVectorStore.connect(pgvector, 1024)
    try:
        assert len(store) == 200
    finally:
        store.close()


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://amp:dummy-secret-0000@127.0.0.1:1/amp",  # nothing listens
        "postgresql://amp:dummy-secret-0000@127.0.0.1:1/amp?sslmode=prefer",
        "mysql://amp:dummy-secret-0000@127.0.0.1/amp",
        "postgresql://amp:dummy-secret-0000@127.0.0.1:port/amp",
    ],
)
def test_a_dsn_that_does_not_work_is_refused_without_its_password(dsn: str) -> None:
    with pytest.raises(Exception) as refused:  # noqa: PT011 (the driver's or ours)
        vector_store_from({PGVECTOR_DSN_VARIABLE: dsn}, 1024)

    shown = "".join(traceback.format_exception(refused.value))
    assert "dummy-secret-0000" not in shown


def test_the_agent_records_its_metrics_in_the_registry_it_is_given(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("dummy-rag-agent-token-0000\n")
    registry = CollectorRegistry()

    build(["--pii-service", "http://pii:8080", "--token-file", str(token)], {}, registry)

    labels = {"outcome": "ok"}
    assert registry.get_sample_value("amp_rag_model_call_seconds_count", labels) == 0.0


def test_an_imported_corpus_goes_to_its_own_table(pgvector: str, tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("dummy-rag-agent-token-0000\n")
    corpus = tmp_path / "job-radar.jsonl.gz"
    corpus.write_bytes(gzip.compress(dumps(load_postings()[:3]).encode()))

    build(
        [
            "--pii-service",
            "http://pii:8080",
            "--token-file",
            str(token),
            "--corpus",
            str(corpus),
            "--vector-table",
            "rag_posting_vectors_job_radar",
        ],
        {PGVECTOR_DSN_VARIABLE: pgvector},
    )

    store = PgVectorStore.connect(pgvector, 1024, table="rag_posting_vectors_job_radar")
    try:
        assert len(store) == 3
    finally:
        store.close()


def test_a_vector_table_that_is_no_plain_identifier_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        build(
            [
                "--pii-service",
                "http://pii:8080",
                "--token-file",
                str(tmp_path / "token"),
                "--vector-table",
                "postings; DROP TABLE x",
            ],
            {},
        )
