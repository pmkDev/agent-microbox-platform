"""``amp-pii-service``: serve the PII service with uvicorn, and its metrics on a second port.

In the cluster, callers are verified with the TokenReview API using the pod's own
service-account token and CA, the mapping lives in Redis, and the upstream is the key
proxy. ``--store memory`` is for local development only: it holds one replica's mapping.
"""

import argparse
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import uvicorn
from amp_common.limits import Limit, Limiter
from amp_common.logs import JsonLogger
from prometheus_client import CollectorRegistry, start_http_server
from redis.asyncio import Redis

from amp_pii_service.app import create_app
from amp_pii_service.auth import CallerKind, TokenReviewVerifier
from amp_pii_service.detection import PresidioDetector
from amp_pii_service.mapping import InMemoryMappingStore, MappingStore, RedisMappingStore
from amp_pii_service.streaming import STREAM_MODES

_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _limit(text: str) -> Limit:
    """``PER_SECOND:BURST``, for example ``2:30``."""
    rate, _, burst = text.partition(":")
    try:
        return Limit(per_second=float(rate), burst=int(burst))
    except ValueError as problem:
        raise argparse.ArgumentTypeError(
            f"{text!r}: expected PER_SECOND:BURST ({problem})"
        ) from None


def _redis_url(text: str) -> str:
    """A Redis URL without a password: a password on the command line shows in ``ps``."""
    url = urlsplit(text)
    if url.password is not None or "password" in parse_qs(url.query):
        raise argparse.ArgumentTypeError(
            "the URL must not carry a password (it would show in the process list); "
            "put the password in a file and pass --redis-password-file"
        )
    return text


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="amp-pii-service")
    p.add_argument("--upstream", required=True, help="the key proxy's base URL")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--metrics-port", type=int, default=9090)
    p.add_argument(
        "--models-dir",
        type=Path,
        default=Path("/opt/amp/spacy-models"),
        help="where `amp-pii-models install` put the spaCy models",
    )
    p.add_argument("--store", choices=["redis", "memory"], default="redis")
    p.add_argument(
        "--redis-url",
        type=_redis_url,
        default="redis://localhost:6379/0",
        help="without a password (refused otherwise; see --redis-password-file)",
    )
    p.add_argument("--redis-password-file", type=Path)
    p.add_argument("--ttl-seconds", type=int, default=24 * 3600, help="idle time of a session")
    p.add_argument("--audience", default="amp-pii-service")
    p.add_argument("--api-server", default="https://kubernetes.default.svc")
    p.add_argument("--token-file", type=Path, default=_SERVICE_ACCOUNT / "token")
    p.add_argument("--ca-file", type=Path, default=_SERVICE_ACCOUNT / "ca.crt")
    p.add_argument(
        "--forwarder-account",
        action="append",
        default=[],
        help="service-account user name of forwarders (repeatable)",
    )
    p.add_argument(
        "--rag-agent-account",
        action="append",
        default=[],
        help="service-account user name of the RAG agent (repeatable)",
    )
    p.add_argument(
        "--stream-mode",
        choices=STREAM_MODES,
        default="true-streaming",
        help="re-identify streamed answers while they stream, or buffer and replay them",
    )
    p.add_argument(
        "--allow-unscanned-media",
        action="store_true",
        help="pass image blocks and documents without a text source to the upstream "
        "unscanned, instead of refusing them (off by default; logged as a warning)",
    )
    p.add_argument("--limit-key", type=_limit, default=Limit(per_second=10, burst=100))
    p.add_argument("--limit-session", type=_limit, default=Limit(per_second=2, burst=30))
    p.add_argument("--limit-visitor", type=_limit, default=Limit(per_second=0.2, burst=10))
    return p


def _store(args: argparse.Namespace) -> MappingStore:
    if args.store == "memory":
        return InMemoryMappingStore(ttl_seconds=args.ttl_seconds)
    password = args.redis_password_file.read_text().strip() if args.redis_password_file else None
    # redis-py leaves from_url's connection keyword arguments untyped.
    redis_class: Any = Redis
    redis: Redis = redis_class.from_url(args.redis_url, password=password, decode_responses=True)
    return RedisMappingStore(redis, ttl_seconds=args.ttl_seconds)


def build(argv: Sequence[str] | None = None) -> tuple[Any, argparse.Namespace, CollectorRegistry]:
    """The app, its arguments and its metrics registry, from the command line."""
    p = parser()
    args = p.parse_args(argv)
    callers: dict[str, CallerKind] = {
        **dict.fromkeys(args.forwarder_account, "forwarder"),
        **dict.fromkeys(args.rag_agent_account, "rag-agent"),
    }
    if not callers:
        p.error("name at least one --forwarder-account or --rag-agent-account")
    verifier = TokenReviewVerifier(
        api_server=args.api_server,
        audience=args.audience,
        callers=callers,
        token_file=args.token_file,
        ca_file=args.ca_file if args.ca_file.exists() else None,
    )
    logger = JsonLogger(service="pii")
    if args.allow_unscanned_media:
        logger.event(
            "unscanned_media_allowed",
            level="warning",
            message="image blocks and documents without a text source reach the upstream "
            "unscanned: personal data in them is not pseudonymized",
        )
    registry = CollectorRegistry()
    app = create_app(
        upstream_url=args.upstream,
        detector=PresidioDetector(args.models_dir),
        store=_store(args),
        verifier=verifier,
        limiter=Limiter(
            {"key": args.limit_key, "session": args.limit_session, "visitor": args.limit_visitor}
        ),
        registry=registry,
        logger=logger,
        stream_mode=args.stream_mode,
        allow_unscanned_media=args.allow_unscanned_media,
    )
    return app, args, registry


def main(argv: Sequence[str] | None = None) -> None:
    app, args, registry = build(argv)
    start_http_server(args.metrics_port, addr=args.host, registry=registry)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
