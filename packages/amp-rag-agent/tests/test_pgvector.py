"""The pgvector store beyond the shared contract (``test_retrieval.py``): a table that
outlives the process, connections that fail, and its configuration.

These run against a real Postgres with pgvector (the ``pgvector`` fixture): CI's service
container, or the same pinned image started with Docker.
"""

import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import pg8000.native  # pyright: ignore[reportMissingTypeStubs]
import pytest
from amp_rag_agent.pgvector import PgVectorStore


@pytest.fixture
def table() -> str:
    return f"vectors_{uuid.uuid4().hex}"


@pytest.fixture
def store(pgvector: str, table: str) -> Iterator[PgVectorStore]:
    opened = PgVectorStore.connect(pgvector, 2, table=table)
    yield opened
    opened.close()


def test_the_vectors_outlive_the_store_that_wrote_them(
    pgvector: str, table: str, store: PgVectorStore
) -> None:
    store.upsert([("a", [1.0, 0.0]), ("b", [0.0, 1.0])])
    store.close()

    again = PgVectorStore.connect(pgvector, 2, table=table)  # the schema exists already
    try:
        assert len(again) == 2
        assert [hit.posting_id for hit in again.nearest([0.0, 1.0], 1)] == ["b"]
    finally:
        again.close()


def test_a_table_of_other_dimensions_is_refused(
    pgvector: str, table: str, store: PgVectorStore
) -> None:
    with pytest.raises(ValueError, match="dimensions"):
        PgVectorStore.connect(pgvector, 3, table=table)


def test_the_store_reconnects_when_postgres_drops_its_connection(
    pgvector: str, table: str, store: PgVectorStore
) -> None:
    store.upsert([("a", [1.0, 0.0])])
    admin = admin_connection(pgvector)
    try:  # as when Postgres restarts or a proxy drops an idle connection
        admin.run(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE pid <> pg_backend_pid() AND strpos(query, :table) > 0",
            table=table,
        )
    finally:
        admin.close()

    store.upsert([("b", [0.0, 1.0])])
    assert [hit.posting_id for hit in store.nearest([0.0, 1.0], 2)] == ["b", "a"]


def admin_connection(dsn: str) -> Any:
    """A second connection to the test database, for what the store must not do itself."""
    parts = urlsplit(dsn)
    return pg8000.native.Connection(
        parts.username or "",
        host=parts.hostname or "127.0.0.1",
        port=parts.port or 5432,
        database=parts.path.lstrip("/"),
        password=parts.password,
    )
