"""The PII service's ASGI application: ``POST /v1/messages`` and ``/v1/messages/count_tokens``.

For every call, in this order:

1. The caller authenticates with a bearer token (``401 authentication_error`` if not).
2. The session comes from ``X-Run-Id`` for a forwarder and ``X-Amp-Session`` for the RAG
   agent; the RAG agent may name a visitor with ``X-Amp-Visitor`` (``400`` if the session
   is missing or malformed). Sessions are namespaced by caller, so no caller can reach
   another caller's mapping.
3. Limits per key (the caller), session and visitor (``429 rate_limit_error``).
4. The request is pseudonymized and passed to the upstream (the key proxy) with only the
   Messages API headers; the caller's token and session headers never leave the service.
   Content it cannot scan is refused with ``400 invalid_request_error``: images and
   documents without a text source too, unless unscanned media is explicitly allowed.
5. The JSON answer is re-identified and returned with the upstream's status. An event
   stream is re-identified while it streams, or buffered and replayed
   (:mod:`amp_pii_service.streaming`).
6. A forwarder's answer also says how many PII values its request held
   (:data:`PII_DETECTIONS_HEADER`, a count and nothing else): the forwarder logs it, and
   the run's PII detection rate, a drift signal, is computed from those log lines. Only an
   answer that came from the upstream carries it.

``POST /amp/v1/pseudonymize`` takes steps 1 to 3 too and gives the RAG agent texts for
its traces in pseudonymized form, with the session's pseudonyms and counts per entity
type; nothing goes upstream.
"""

import asyncio
import hashlib
import json
import math
import ssl
import time
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any, cast

import anyio
import httpx
from amp_common.ids import SESSION_ID
from amp_common.limits import Limiter
from amp_common.logs import JsonLogger, RequestLogMiddleware
from prometheus_client import CollectorRegistry, Counter
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from amp_pii_service.auth import Caller, Verifier
from amp_pii_service.detection import Detector, Finding
from amp_pii_service.lines import lines_of
from amp_pii_service.mapping import MappingStore
from amp_pii_service.messages import UnsupportedContentError
from amp_pii_service.pseudonymize import pseudonymize_request, reidentify_response
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.run_log import CallRecorder, InMemoryRunLogStore, RunLogFullError, RunLogStore
from amp_pii_service.streaming import StreamMode, reidentify_stream
from amp_pii_service.traces import CallTrace, RunTracer

MESSAGES = "/v1/messages"
COUNT_TOKENS = "/v1/messages/count_tokens"
#: Not a Messages API path: the RAG agent's texts in pseudonymized form, for its traces.
PSEUDONYMIZE = "/amp/v1/pseudonymize"
#: Not a Messages API path: what a run's model traffic said, for the sandbox service.
RUN_LOG = "/amp/v1/run-log"
#: The Messages API's own limit for a request.
MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_TEXTS = 64
MAX_TEXT_LENGTH = 100_000

#: Request headers passed to the upstream. Everything else, credentials and the session
#: headers among them, stays here.
_FORWARDED_REQUEST_HEADERS = ("anthropic-version", "anthropic-beta", "accept", "user-agent")
#: Response headers passed back to the caller.
_PASSED_BACK = ("request-id", "retry-after", "cache-control")
_PASSED_BACK_PREFIXES = ("anthropic-ratelimit-",)
#: The response header that tells a forwarder how many PII values were detected in its
#: request. The forwarder removes it before the answer goes on to the box.
PII_DETECTIONS_HEADER = "x-amp-pii-detections"
_SESSION_ID = SESSION_ID
_UPSTREAM_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
_STREAM_BROKEN = (
    "event: error\ndata: "
    + json.dumps(
        {
            "type": "error",
            "error": {"type": "api_error", "message": "the upstream stream broke off"},
        }
    )
    + "\n\n"
).encode()


def _error(status: int, kind: str, message: str, headers: dict[str, str] | None = None) -> Response:
    body = {"type": "error", "error": {"type": kind, "message": message}}
    return JSONResponse(body, status_code=status, headers=headers)


class Metrics:
    """Detection and refusal counters, in their own registry."""

    def __init__(self, registry: CollectorRegistry) -> None:
        self.detections = Counter(
            "amp_pii_detections",
            "PII values detected in requests, by entity type and the language analysed.",
            ["entity_type", "language"],
            registry=registry,
        )
        self.refusals = Counter(
            "amp_pii_refusals",
            "Requests the PII service refused, by reason.",
            ["reason"],
            registry=registry,
        )


def session_key(caller: Caller, session: str) -> str:
    """The mapping store's session: the caller's kind and identity plus its session id."""
    return f"{caller.kind}\x00{caller.principal}\x00{session}"


def create_app(
    *,
    upstream_url: str,
    detector: Detector,
    store: MappingStore,
    verifier: Verifier,
    limiter: Limiter | None = None,
    registry: CollectorRegistry | None = None,
    logger: JsonLogger | None = None,
    stream_mode: StreamMode = "true-streaming",
    allow_unscanned_media: bool = False,
    upstream_ca_file: Path | None = None,
    run_log: RunLogStore | None = None,
    run_tracer: RunTracer | None = None,
) -> Any:
    """The PII service in front of ``upstream_url``, as an ASGI app with request logging.

    ``limiter`` dimensions are ``key``, ``session`` and ``visitor``. Metrics go to
    ``registry`` (a fresh one by default); serve it with :mod:`amp_pii_service.server`.
    ``stream_mode`` is how a streamed answer is re-identified. Image blocks and documents
    without a text source are refused (``400``) unless ``allow_unscanned_media``, which
    passes them to the upstream unscanned. ``upstream_ca_file`` is the only CA an HTTPS
    upstream is trusted by (on Cloudflare Containers the one that re-signs intercepted
    HTTPS); by default the public ones. ``run_log`` is where the runs' model traffic waits
    for the sandbox service (in process memory by default); ``run_tracer`` gets it in
    pseudonymized form (by default nobody does).
    """
    metrics = Metrics(registry if registry is not None else CollectorRegistry())
    log = logger if logger is not None else JsonLogger(service="pii")
    runs: RunLogStore = run_log if run_log is not None else InMemoryRunLogStore()
    # trust_env=False: no proxy or netrc from the environment; the upstream is reached directly.
    verify: ssl.SSLContext | bool = (
        ssl.create_default_context(cafile=str(upstream_ca_file)) if upstream_ca_file else True
    )
    http = httpx.AsyncClient(
        base_url=upstream_url, timeout=_UPSTREAM_TIMEOUT, trust_env=False, verify=verify
    )

    async def authenticate(request: Request) -> Caller | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        return await verifier.verify(token.strip())

    async def admit(request: Request) -> tuple[Caller, str] | Response:
        """Authentication, the session and the limits: the caller and its session key."""
        log_fields: dict[str, object] = {}
        request.state.log_fields = log_fields
        caller = await authenticate(request)
        if caller is None:
            metrics.refusals.labels(reason="unauthenticated").inc()
            return _error(
                401, "authentication_error", "the PII service needs a valid service-account token"
            )
        log_fields["caller_kind"] = caller.kind
        if caller.kind == "sandbox-service":
            return _error(403, "permission_error", f"the sandbox service may only use {RUN_LOG}")
        header = "x-run-id" if caller.kind == "forwarder" else "x-amp-session"
        session = request.headers.get(header, "")
        if _SESSION_ID.fullmatch(session) is None:
            metrics.refusals.labels(reason="no_session").inc()
            return _error(
                400, "invalid_request_error", f"{header}: a session id of 1-128 [A-Za-z0-9._:-]"
            )
        key = session_key(caller, session)
        log_fields["session_digest"] = hashlib.sha256(key.encode()).hexdigest()[:16]
        if caller.kind == "forwarder":
            log_fields["run_id"] = session
        visitor = request.headers.get("x-amp-visitor") if caller.kind == "rag-agent" else None
        if limiter is not None:
            refusal = limiter.check({"key": caller.principal, "session": key, "visitor": visitor})
            if refusal is not None:
                metrics.refusals.labels(reason=f"limit_{refusal.dimension}").inc()
                log_fields["limit"] = refusal.dimension
                retry_after = str(max(1, math.ceil(refusal.retry_after_seconds)))
                return _error(
                    429,
                    "rate_limit_error",
                    f"the {refusal.dimension} limit of the PII service is reached",
                    headers={"retry-after": retry_after},
                )
        return caller, key

    def count(findings: list[Finding], log_fields: dict[str, object]) -> None:
        counts: dict[str, int] = {}
        for finding in findings:
            metrics.detections.labels(
                entity_type=finding.entity_type, language=finding.language
            ).inc()
            counts[finding.entity_type] = counts.get(finding.entity_type, 0) + 1
        log_fields["detections"] = counts

    traces: set[asyncio.Task[None]] = set()

    def trace(run_id: str, model_call: int, key: str) -> Callable[[CallTrace], None] | None:
        """Start tracing a model call; the result sends it, in the background."""
        if run_tracer is None:
            return None
        observation = run_tracer.start(run_id, model_call)

        async def mask(texts: Sequence[str]) -> list[str]:
            return (await pseudonymize_all(texts, key))[0]

        async def send(call: CallTrace, end_ns: int) -> None:
            try:
                observation.end(await call.masked(mask), end_ns=end_ns)
            except Exception as problem:  # the run goes on without its trace
                log.event("trace_failed", level="error", error=type(problem).__name__)

        def ended(call: CallTrace) -> None:
            task = asyncio.create_task(send(call, time.time_ns()))
            traces.add(task)
            task.add_done_callback(traces.discard)

        return ended

    async def pseudonymize_all(texts: Sequence[str], key: str) -> tuple[list[str], list[Finding]]:
        wrapped = {
            "messages": [{"role": "user", "content": [{"type": "text", "text": t} for t in texts]}]
        }
        pseudonymized, findings = await pseudonymize_request(wrapped, key, detector, store)
        return [block["text"] for block in pseudonymized["messages"][0]["content"]], findings

    async def handle(request: Request) -> Response:
        admitted = await admit(request)
        if isinstance(admitted, Response):
            return admitted
        caller, key = admitted
        content = bytearray()
        async for chunk in request.stream():
            content += chunk
            if len(content) > MAX_BODY_BYTES:
                return _error(
                    413,
                    "request_too_large",
                    f"a request may have at most {MAX_BODY_BYTES // (1024 * 1024)} MiB",
                )
        try:
            body = json.loads(content)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return _error(400, "invalid_request_error", "the body must be a JSON object")
        body = cast(dict[str, Any], body)
        if caller.kind != "forwarder" or request.url.path != MESSAGES:
            return await _answer(request, caller, key, body, None)
        run_id = request.headers["x-run-id"]
        try:
            model_call = await runs.begin_call(run_id)
        except RunLogFullError as full:
            metrics.refusals.labels(reason="run_log_full").inc()
            if full.retry:
                return _error(503, "overloaded_error", str(full))
            return _error(403, "permission_error", str(full))
        recorder = CallRecorder(runs, run_id, model_call, trace(run_id, model_call, key))
        try:
            answer = await _answer(request, caller, key, body, recorder)
        except BaseException:
            await recorder.end()
            raise
        if not isinstance(answer, StreamingResponse):  # a stream ends its call itself
            await recorder.end()
        return answer

    async def _answer(
        request: Request,
        caller: Caller,
        key: str,
        body: dict[str, Any],
        recorder: CallRecorder | None,
    ) -> Response:
        log_fields: dict[str, object] = request.state.log_fields

        async def refuse(status: int, kind: str, message: str) -> Response:
            if recorder is not None:
                await recorder.error(status, {"error": {"message": message}})
            return _error(status, kind, message)

        try:
            pseudonymized, findings = await pseudonymize_request(
                body, key, detector, store, allow_unscanned_media=allow_unscanned_media
            )
        except UnsupportedContentError as problem:
            metrics.refusals.labels(reason="unsupported_content").inc()
            return await refuse(400, "invalid_request_error", str(problem))
        count(findings, log_fields)
        if recorder is not None:
            await recorder.request(body, pseudonymized)
        headers = {
            name: request.headers[name]
            for name in _FORWARDED_REQUEST_HEADERS
            if name in request.headers
        }
        headers["content-type"] = "application/json"
        upstream_request = http.build_request(
            "POST",
            request.url.path + (f"?{request.url.query}" if request.url.query else ""),
            content=json.dumps(pseudonymized, ensure_ascii=False).encode(),
            headers=headers,
        )
        try:
            answer = await http.send(upstream_request, stream=True)
        except httpx.HTTPError as problem:
            log_fields["upstream_error"] = type(problem).__name__
            return await refuse(502, "api_error", "the PII service cannot reach its upstream")
        log_fields["upstream_status"] = answer.status_code
        passed = {
            name: value
            for name, value in answer.headers.items()
            if name in _PASSED_BACK or name.startswith(_PASSED_BACK_PREFIXES)
        }
        if caller.kind == "forwarder":
            passed[PII_DETECTIONS_HEADER] = str(len(findings))
        content_type = answer.headers.get("content-type", "")
        if answer.status_code == 200 and content_type.startswith("text/event-stream"):
            return StreamingResponse(
                _stream_back(answer, key, log_fields, recorder),
                headers=passed,
                media_type="text/event-stream",
            )
        try:
            await answer.aread()
        except httpx.HTTPError as problem:
            log_fields["upstream_error"] = type(problem).__name__
            return await refuse(502, "api_error", "the PII service cannot reach its upstream")
        finally:
            await answer.aclose()
        try:
            decoded = answer.json()
        except ValueError:
            decoded = None
        if not isinstance(decoded, dict):
            if recorder is not None:
                await recorder.error(answer.status_code, None)
            return Response(
                answer.content,
                status_code=answer.status_code,
                headers=passed,
                media_type=answer.headers.get("content-type"),
            )
        decoded = cast(dict[str, Any], decoded)
        reidentified = await reidentify_response(decoded, key, store)
        if recorder is not None and answer.status_code == 200:
            await recorder.message(reidentified, decoded)
        elif recorder is not None:
            await recorder.error(answer.status_code, reidentified, decoded)
        return JSONResponse(reidentified, status_code=answer.status_code, headers=passed)

    async def _noting(lines: AsyncIterator[str], recorder: CallRecorder) -> AsyncIterator[str]:
        async for line in lines:
            recorder.raw_line(line)
            yield line

    async def _stream_back(
        answer: httpx.Response,
        key: str,
        log_fields: dict[str, object],
        recorder: CallRecorder | None,
    ) -> AsyncIterator[bytes]:
        try:
            lines = lines_of(answer.aiter_text())
            if recorder is not None:
                lines = _noting(lines, recorder)
            async for chunk in reidentify_stream(lines, key, store, stream_mode):
                if recorder is not None:
                    # Before the agent gets it, and so before it can act on it.
                    await recorder.events(chunk.decode())
                yield chunk
        except httpx.HTTPError as problem:
            # The status is sent already: the stream ends with an error event instead.
            log_fields["upstream_error"] = type(problem).__name__
            if recorder is not None:
                await recorder.events(_STREAM_BROKEN.decode())
            yield _STREAM_BROKEN
        finally:
            # Also when the agent hung up, which cancels this task: its call still ends.
            with anyio.CancelScope(shield=True):
                await answer.aclose()
                if recorder is not None:
                    await recorder.end()

    async def pseudonymize_texts(request: Request) -> Response:
        admitted = await admit(request)
        if isinstance(admitted, Response):
            return admitted
        caller, key = admitted
        if caller.kind != "rag-agent":
            return _error(
                403, "permission_error", f"{PSEUDONYMIZE}: only for the RAG agent's traces"
            )
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        texts = cast(dict[str, Any], body).get("texts") if isinstance(body, dict) else None
        if (
            not isinstance(texts, list)
            or len(cast(list[Any], texts)) > MAX_TEXTS
            or not all(
                isinstance(t, str) and len(t) <= MAX_TEXT_LENGTH for t in cast(list[Any], texts)
            )
        ):
            return _error(
                400,
                "invalid_request_error",
                f'the body must be {{"texts": [...]}} with at most {MAX_TEXTS} strings '
                f"of at most {MAX_TEXT_LENGTH} characters",
            )
        result, findings = await pseudonymize_all(cast(list[str], texts), key)
        count(findings, request.state.log_fields)
        counts: dict[str, int] = {}
        for text in result:
            for match in PATTERN.finditer(text):
                counts[match.group(1)] = counts.get(match.group(1), 0) + 1
        return JSONResponse({"texts": result, "counts": counts})

    async def read_run_log(request: Request) -> Response:
        caller = await authenticate(request)
        if caller is None:
            metrics.refusals.labels(reason="unauthenticated").inc()
            return _error(
                401, "authentication_error", "the PII service needs a valid service-account token"
            )
        if caller.kind != "sandbox-service":
            return _error(403, "permission_error", f"{RUN_LOG}: only for the sandbox service")
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        body = cast(dict[str, Any], body) if isinstance(body, dict) else {}
        run_id, stream, after = body.get("run_id"), body.get("stream"), body.get("after")
        if (
            not isinstance(run_id, str)
            or _SESSION_ID.fullmatch(run_id) is None
            or not (stream is None or isinstance(stream, str))
            or not isinstance(after, int)
            or after < 0
        ):
            return _error(
                400,
                "invalid_request_error",
                'the body must be {"run_id": "...", "stream": "..." or null, "after": 0}',
            )
        page = await runs.read(run_id, stream, after)
        # The collector asks every second: only what goes wrong is worth a log line.
        request.state.log_only_failures = True
        return JSONResponse(
            {
                "stream": page.stream,
                "after": page.after,
                "entries": [json.loads(entry) for entry in page.entries],
                "open_calls": page.open_calls,
            }
        )

    async def not_found(request: Request) -> Response:
        return _error(404, "not_found_error", f"{request.url.path}: not served by the PII service")

    app = Starlette(
        routes=[
            Route(MESSAGES, handle, methods=["POST"]),
            Route(COUNT_TOKENS, handle, methods=["POST"]),
            Route(PSEUDONYMIZE, pseudonymize_texts, methods=["POST"]),
            Route(RUN_LOG, read_run_log, methods=["POST"]),
            Route("/{path:path}", not_found, methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
        ]
    )
    return RequestLogMiddleware(app, log)
