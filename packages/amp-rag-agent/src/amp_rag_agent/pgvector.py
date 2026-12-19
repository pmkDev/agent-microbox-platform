"""The vector store in Postgres with pgvector: the deployed :class:`VectorStore`.

One table per store, ``posting_id text`` and ``embedding vector(<dimensions>)``, searched
by cosine distance (``<=>``) through an HNSW index. The schema is created idempotently
when the store is opened. The driver is pg8000 (BSD-3-Clause, pure Python, synchronous
like the :class:`VectorStore` interface); why pg8000 and HNSW: see the package README.
"""

import re
import ssl
import threading
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, unquote, urlsplit

import pg8000.native  # pyright: ignore[reportMissingTypeStubs]

from amp_rag_agent.retrieval import Hit

#: The table the agent's store uses unless told otherwise.
DEFAULT_TABLE = "rag_posting_vectors"
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")
#: How many candidates HNSW keeps while searching: pgvector's default, and its maximum.
#: An HNSW scan returns at most ``hnsw.ef_search`` rows, so a query for more raises it.
_EF_SEARCH_DEFAULT = 40
_EF_SEARCH_MAX = 1000
_CONNECT_TIMEOUT_SECONDS = 10
#: pg8000 raises this when the connection is gone (network error, closed).
_ConnectionLost = pg8000.native.InterfaceError

#: The statements, by name. ``{table}`` is a checked identifier (:data:`_IDENTIFIER`) and
#: ``{dimensions}`` an int; every value goes in as a parameter.
_STATEMENTS = {
    "lock": "SELECT pg_advisory_xact_lock(hashtext(:table))",
    "extension": "CREATE EXTENSION IF NOT EXISTS vector",
    "table": (
        "CREATE TABLE IF NOT EXISTS {table} ("
        " posting_id text PRIMARY KEY, embedding vector({dimensions}) NOT NULL)"
    ),
    "column_type": (
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute"
        " WHERE attrelid = CAST(:table AS regclass) AND attname = 'embedding'"
    ),
    # HNSW, not IVFFlat: it needs no rows to train on, so it is created with the table.
    "index": (
        "CREATE INDEX IF NOT EXISTS {table}_embedding_idx"
        " ON {table} USING hnsw (embedding vector_cosine_ops)"
    ),
    "upsert": (
        "INSERT INTO {table} (posting_id, embedding)"
        " SELECT id, CAST(v AS vector({dimensions}))"
        " FROM unnest(CAST(:ids AS text[]), CAST(:vectors AS text[])) AS u(id, v)"
        " ON CONFLICT (posting_id) DO UPDATE SET embedding = EXCLUDED.embedding"
    ),
    "ef_search": "SELECT set_config('hnsw.ef_search', :ef, false)",
    "nearest": (
        "SELECT posting_id, 1 - (embedding <=> CAST(:q AS vector)) FROM {table}"
        " ORDER BY embedding <=> CAST(:q AS vector), posting_id LIMIT :k"
    ),
    "by_id": "SELECT posting_id, 0.0 FROM {table} ORDER BY posting_id LIMIT :k",
    "count": "SELECT count(*) FROM {table}",
}


class _Connection(Protocol):
    """The part of ``pg8000.native.Connection`` the store uses (pg8000 has no types)."""

    def run(self, sql: str, **params: Any) -> list[list[Any]] | None: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class _Dsn:
    """Where and as whom to connect; :func:`repr` leaves the password out."""

    user: str
    host: str
    port: int
    database: str | None
    password: str | None
    tls: bool

    def __repr__(self) -> str:
        return f"_Dsn({self.user}@{self.host}:{self.port}/{self.database}, tls={self.tls})"

    @classmethod
    def parse(cls, dsn: str) -> "_Dsn":
        """``postgresql://user:password@host:port/database?sslmode=disable|verify-full``.

        Errors never repeat the DSN: it holds the password.
        """
        try:
            parts = urlsplit(dsn)
            port = parts.port or 5432
        except ValueError:
            raise ValueError("the Postgres DSN is not a URL") from None
        if parts.scheme not in ("postgresql", "postgres") or not parts.hostname:
            raise ValueError("the Postgres DSN must be postgresql://user:password@host/database")
        modes = parse_qs(parts.query).get("sslmode", ["disable"])
        if modes not in (["disable"], ["verify-full"]):
            raise ValueError("the Postgres DSN's sslmode must be disable or verify-full")
        return cls(
            user=unquote(parts.username or ""),
            host=parts.hostname,
            port=port,
            database=unquote(parts.path.lstrip("/")) or None,
            password=None if parts.password is None else unquote(parts.password),
            tls=modes == ["verify-full"],
        )

    def open(self) -> _Connection:
        connection = pg8000.native.Connection(
            self.user,
            host=self.host,
            port=self.port,
            database=self.database,
            password=self.password,
            ssl_context=ssl.create_default_context() if self.tls else None,
            timeout=_CONNECT_TIMEOUT_SECONDS,
        )
        return cast(_Connection, connection)


def _literal(vector: Sequence[float]) -> str:
    """``vector`` in pgvector's text form, ``[x,y,...]``."""
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


class PgVectorStore:
    """Posting vectors in a Postgres table, ranked by cosine similarity.

    One connection, used by one call at a time. When Postgres drops it (a restart, an
    idle timeout), the call reconnects and runs once more; every call is idempotent.
    """

    def __init__(self, dsn: _Dsn, dimensions: int, table: str) -> None:
        self._dsn = dsn
        self._dimensions = dimensions
        self._table = table
        self._lock = threading.Lock()
        self._connection: _Connection | None = None
        self._sql = {
            name: statement.format(table=table, dimensions=dimensions)
            for name, statement in _STATEMENTS.items()
        }

    @classmethod
    def connect(cls, dsn: str, dimensions: int, *, table: str = DEFAULT_TABLE) -> "PgVectorStore":
        """The store in ``table`` of the database ``dsn`` names, its schema created if need be.

        Raises ValueError for a table of other dimensions, and pg8000's errors when
        Postgres cannot be reached or refuses.
        """
        if not _IDENTIFIER.fullmatch(table):
            raise ValueError(f"table {table!r} is not a lower-case SQL identifier")
        if dimensions < 1:
            raise ValueError("dimensions must be positive")
        store = cls(_Dsn.parse(dsn), dimensions, table)
        store._session(store._create_schema)
        return store

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _session[T](self, work: Callable[[_Connection], T]) -> T:
        with self._lock:
            if self._connection is None:
                self._connection = self._dsn.open()
            try:
                return work(self._connection)
            except _ConnectionLost:
                self._drop()
                self._connection = self._dsn.open()
                return work(self._connection)

    def _drop(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with suppress(_ConnectionLost):  # closed already
                connection.close()

    def _create_schema(self, connection: _Connection) -> None:
        sql = self._sql
        connection.run("BEGIN")
        try:
            # Two agents starting at once would race on CREATE ... IF NOT EXISTS.
            connection.run(sql["lock"], table=self._table)
            connection.run(sql["extension"])
            connection.run(sql["table"])
            rows = connection.run(sql["column_type"], table=self._table) or []
            found = rows[0][0] if rows else None
            if found != f"vector({self._dimensions})":
                raise ValueError(
                    f"table {self._table} holds {found}, not {self._dimensions} dimensions"
                )
            connection.run(sql["index"])
            connection.run("COMMIT")
        except BaseException:
            with suppress(_ConnectionLost):  # gone, and the transaction with it
                connection.run("ROLLBACK")
            raise

    def upsert(self, items: Iterable[tuple[str, Sequence[float]]]) -> None:
        ids: list[str] = []
        vectors: list[str] = []
        for posting_id, vector in items:
            if len(vector) != self._dimensions:
                raise ValueError(
                    f"{posting_id}: {len(vector)} dimensions, the store has {self._dimensions}"
                )
            ids.append(posting_id)
            vectors.append(_literal(vector))
        if not ids:
            return
        self._session(lambda c: c.run(self._sql["upsert"], ids=ids, vectors=vectors))

    def nearest(self, vector: Sequence[float], k: int) -> list[Hit]:
        if any(vector):
            sql, params = self._sql["nearest"], {"q": _literal(vector), "k": k}
        else:
            # pgvector's cosine distance to a vector of zeros is NaN; its dot product with
            # every posting is 0, so every posting is as near as any other.
            sql, params = self._sql["by_id"], {"k": k}
        ef_search = str(min(_EF_SEARCH_MAX, max(_EF_SEARCH_DEFAULT, k)))

        def search(connection: _Connection) -> list[list[Any]]:
            connection.run(self._sql["ef_search"], ef=ef_search)
            return connection.run(sql, **params) or []

        return [Hit(str(row[0]), float(row[1])) for row in self._session(search)]

    def __len__(self) -> int:
        rows = self._session(lambda c: c.run(self._sql["count"])) or []
        return int(rows[0][0])

    def close(self) -> None:
        """Close the connection; closing again does nothing."""
        with self._lock:
            self._drop()
