"""``amp-rag-agent``: serve the RAG agent with uvicorn.

The PII service is the agent's only way to a model; there is no option for another. The
agent authenticates to it with its projected service-account token, read from
``--token-file`` on every call so a rotated token is picked up. Traces go to Langfuse
when ``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY`` and ``LANGFUSE_BASE_URL`` are set,
and nowhere otherwise. The posting vectors go to pgvector when ``AMP_RAG_PGVECTOR_DSN``
is set (from a Kubernetes Secret), and stay in process memory otherwise. Metrics
(:mod:`amp_rag_agent.metrics`) are served on ``--metrics-port`` for Prometheus.
"""

import argparse
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import uvicorn
from amp_common.limits import Limit, Limiter, limit_argument
from amp_corpus import load_postings
from prometheus_client import CollectorRegistry, start_http_server

from amp_rag_agent.agent import DEFAULT_K, DEFAULT_MODEL, RagAgent
from amp_rag_agent.app import create_app
from amp_rag_agent.metrics import RagMetrics
from amp_rag_agent.pgvector import DEFAULT_TABLE, PgVectorStore
from amp_rag_agent.retrieval import HashingEmbedder, InMemoryVectorStore, Retriever, VectorStore
from amp_rag_agent.tracing import LangfuseTracer, NullTracer, Tracer

LANGFUSE_VARIABLES = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
#: ``postgresql://user:password@host:port/database[?sslmode=verify-full]``; holds a password.
PGVECTOR_DSN_VARIABLE = "AMP_RAG_PGVECTOR_DSN"
_TABLE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def tracer_from(environment: Mapping[str, str]) -> Tracer:
    """Langfuse if all of :data:`LANGFUSE_VARIABLES` are set, else no tracing."""
    public_key, secret_key, base_url = (environment.get(name) for name in LANGFUSE_VARIABLES)
    if not (public_key and secret_key and base_url):
        return NullTracer()
    return LangfuseTracer(public_key=public_key, secret_key=secret_key, base_url=base_url)


def vector_store_from(
    environment: Mapping[str, str], dimensions: int, table: str = DEFAULT_TABLE
) -> VectorStore:
    """pgvector (in ``table``) if :data:`PGVECTOR_DSN_VARIABLE` is set, else process memory."""
    dsn = environment.get(PGVECTOR_DSN_VARIABLE)
    if not dsn:
        return InMemoryVectorStore(dimensions)
    return PgVectorStore.connect(dsn, dimensions, table=table)


def _table(text: str) -> str:
    if _TABLE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError("a table name of [a-z_][a-z0-9_]{0,62}")
    return text


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="amp-rag-agent")
    p.add_argument("--pii-service", required=True, help="the PII service's base URL")
    p.add_argument(
        "--token-file",
        type=Path,
        required=True,
        help="the agent's projected service-account token for the PII service",
    )
    p.add_argument("--model", default=DEFAULT_MODEL, help="the model to ask")
    p.add_argument("--k", type=int, default=DEFAULT_K, help="postings per question")
    p.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help="corpus JSON lines (.gz: compressed), by default the invented corpus",
    )
    p.add_argument(
        "--vector-table",
        type=_table,
        default=DEFAULT_TABLE,
        help="the pgvector table of this corpus, so another corpus's vectors are never searched",
    )
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--metrics-port", type=int, default=9090, help="port for /metrics")
    # Each question makes two calls to the PII service (the model call and the texts for
    # its traces), so these stay below half the PII service's own session and visitor limits.
    p.add_argument(
        "--limit-session",
        type=limit_argument,
        default=Limit(per_second=1, burst=15),
        help="questions per chat session, PER_SECOND:BURST",
    )
    p.add_argument(
        "--limit-visitor",
        type=limit_argument,
        default=Limit(per_second=0.1, burst=5),
        help="questions per visitor (X-Amp-Visitor), PER_SECOND:BURST",
    )
    return p


def build_limiter(args: argparse.Namespace) -> Limiter:
    """The limits per session and per visitor the arguments configure."""
    return Limiter({"session": args.limit_session, "visitor": args.limit_visitor})


def build(
    argv: Sequence[str],
    environment: Mapping[str, str],
    registry: CollectorRegistry | None = None,
) -> RagAgent:
    """The agent as the arguments and environment configure it, its metrics in ``registry``."""
    args = parser().parse_args(argv)
    token_file: Path = args.token_file

    def token() -> str:
        return token_file.read_text().strip()

    embedder = HashingEmbedder()
    store = vector_store_from(environment, embedder.dimensions, args.vector_table)
    return RagAgent.through_pii_service(
        args.pii_service,
        token=token,
        retriever=Retriever.over(load_postings(args.corpus), embedder=embedder, store=store),
        tracer=tracer_from(environment),
        model=args.model,
        k=args.k,
        metrics=RagMetrics(registry if registry is not None else CollectorRegistry()),
    )


def main(argv: Sequence[str] | None = None) -> None:
    arguments = sys.argv[1:] if argv is None else list(argv)
    args = parser().parse_args(arguments)
    registry = CollectorRegistry()
    agent = build(arguments, os.environ, registry)
    start_http_server(args.metrics_port, addr=args.host, registry=registry)
    uvicorn.run(
        create_app(agent, limiter=build_limiter(args)),
        host=args.host,
        port=args.port,
        log_level="info",
    )
