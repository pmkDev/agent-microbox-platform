"""``amp-rag-agent``: serve the RAG agent with uvicorn.

The PII service is the agent's only way to a model; there is no option for another. The
agent authenticates to it with its projected service-account token, read from
``--token-file`` on every call so a rotated token is picked up. Traces go to Langfuse
when ``LANGFUSE_PUBLIC_KEY``, ``LANGFUSE_SECRET_KEY`` and ``LANGFUSE_BASE_URL`` are set,
and nowhere otherwise.
"""

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import uvicorn
from amp_corpus import load_postings

from amp_rag_agent.agent import DEFAULT_K, DEFAULT_MODEL, RagAgent
from amp_rag_agent.app import create_app
from amp_rag_agent.retrieval import Retriever
from amp_rag_agent.tracing import LangfuseTracer, NullTracer, Tracer

LANGFUSE_VARIABLES = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


def tracer_from(environment: Mapping[str, str]) -> Tracer:
    """Langfuse if all of :data:`LANGFUSE_VARIABLES` are set, else no tracing."""
    public_key, secret_key, base_url = (environment.get(name) for name in LANGFUSE_VARIABLES)
    if not (public_key and secret_key and base_url):
        return NullTracer()
    return LangfuseTracer(public_key=public_key, secret_key=secret_key, base_url=base_url)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="amp-rag-agent")
    parser.add_argument("--pii-service", required=True, help="the PII service's base URL")
    parser.add_argument(
        "--token-file",
        type=Path,
        required=True,
        help="the agent's projected service-account token for the PII service",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="the model to ask")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help="postings per question")
    parser.add_argument("--corpus", type=Path, default=None, help="corpus JSON lines")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    return parser


def build(argv: Sequence[str], environment: Mapping[str, str]) -> RagAgent:
    """The agent as the arguments and environment configure it."""
    args = _parser().parse_args(argv)
    token_file: Path = args.token_file

    def token() -> str:
        return token_file.read_text().strip()

    return RagAgent.through_pii_service(
        args.pii_service,
        token=token,
        retriever=Retriever.over(load_postings(args.corpus)),
        tracer=tracer_from(environment),
        model=args.model,
        k=args.k,
    )


def main(argv: Sequence[str] | None = None) -> None:
    arguments = sys.argv[1:] if argv is None else list(argv)
    args = _parser().parse_args(arguments)
    agent = build(arguments, os.environ)
    uvicorn.run(create_app(agent), host=args.host, port=args.port, log_level="info")
