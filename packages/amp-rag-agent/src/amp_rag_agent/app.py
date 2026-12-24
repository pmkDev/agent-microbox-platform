"""The RAG agent's ASGI application: ``POST /ask``.

There is no login, and a browser on the same machine reaches a port-forward too. So
:class:`amp_common.callers.ProgramsOnly` refuses a web page's request on every path, before
anything else looks at it: ``403 permission_error`` (``code`` ``from_web_page`` or
``unknown_host``) and, for a ``POST`` body that is not marked as JSON, ``415
invalid_request_error`` (``wrong_content_type``).

Request: ``{"question": "...", "session": "..."}``, optionally with ``X-Amp-Visitor``.
The session names the chat; it scopes the PII service's pseudonyms. Answer:
``{"answer": "...", "citations": [{"posting_id", "title", "quote"}], "refused": bool}``.

``400 invalid_request_error`` for a malformed request (nothing is called), ``429
rate_limit_error`` with ``retry-after`` when the session or the visitor is over its limit
(``amp_common.limits``; nothing is called either), a refusal of the model path passed on
with its status (``429`` with ``retry-after``), and ``502 api_error`` when the model path
fails.
"""

import json
import math
from typing import Any, cast

from amp_common.callers import ProgramsOnly, Refusal, own_names
from amp_common.ids import SESSION_ID
from amp_common.limits import Limiter
from amp_common.logs import JsonLogger, RequestLogMiddleware
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from amp_rag_agent.agent import RagAgent
from amp_rag_agent.model import ModelPathError
from amp_rag_agent.tracing import session_digest

MAX_QUESTION_LENGTH = 2000
#: The names a program reaches the agent by: loopback (a port-forward) and its Service's
#: names in the cluster.
HOSTS = own_names("amp-rag-agent")
_SESSION_ID = SESSION_ID
#: Statuses of the model path that are the caller's to see; anything else is a 502.
_PASSED_ON = frozenset({400, 413, 429, 529})


def _error(
    status: int,
    kind: str,
    message: str,
    headers: dict[str, str] | None = None,
    **more: str,
) -> Response:
    body = {"type": "error", "error": {"type": kind, "message": message, **more}}
    return JSONResponse(body, status_code=status, headers=headers)


def _not_a_program(refusal: Refusal) -> Response:
    kind = "permission_error" if refusal.http_status == 403 else "invalid_request_error"
    return _error(refusal.http_status, kind, refusal.message, code=refusal.code)


def create_app(
    agent: RagAgent, *, limiter: Limiter | None = None, logger: JsonLogger | None = None
) -> Any:
    """The RAG agent as an ASGI app with request logging.

    ``limiter`` dimensions are ``session`` (the chat session) and ``visitor``
    (``X-Amp-Visitor``, when sent).
    """

    async def ask(request: Request) -> Response:
        log_fields: dict[str, object] = {}
        request.state.log_fields = log_fields
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        fields = cast(dict[str, Any], body) if isinstance(body, dict) else {}
        question, session = fields.get("question"), fields.get("session")
        if not isinstance(question, str) or not 0 < len(question.strip()) <= MAX_QUESTION_LENGTH:
            return _error(
                400,
                "invalid_request_error",
                f"question: a string of 1-{MAX_QUESTION_LENGTH} characters",
            )
        if not isinstance(session, str) or _SESSION_ID.fullmatch(session) is None:
            return _error(400, "invalid_request_error", "session: 1-128 [A-Za-z0-9._:-]")
        log_fields["session_digest"] = session_digest(session)
        visitor = request.headers.get("x-amp-visitor")
        if limiter is not None:
            refusal = limiter.check({"session": session, "visitor": visitor})
            if refusal is not None:
                log_fields["limit"] = refusal.dimension
                retry_after = str(max(1, math.ceil(refusal.retry_after_seconds)))
                return _error(
                    429,
                    "rate_limit_error",
                    f"the {refusal.dimension} limit of the RAG agent is reached",
                    headers={"retry-after": retry_after},
                )
        try:
            answer = await agent.ask(question, session=session, visitor=visitor)
        except ModelPathError as problem:
            log_fields["model_path_status"] = problem.status
            if problem.status in _PASSED_ON:
                headers = {"retry-after": problem.retry_after} if problem.retry_after else None
                return _error(problem.status, problem.kind, "the model path refused", headers)
            return _error(502, "api_error", "the model path failed")
        log_fields["refused"] = answer.refused
        log_fields["refusal_reason"] = answer.refusal_reason
        log_fields["citations"] = len(answer.citations)
        log_fields["rejected_citations"] = answer.rejected_citations
        return JSONResponse(
            {
                "answer": answer.answer,
                "citations": [
                    {"posting_id": c.posting_id, "title": c.title, "quote": c.quote}
                    for c in answer.citations
                ],
                "refused": answer.refused,
            }
        )

    async def not_found(request: Request) -> Response:
        return _error(404, "not_found_error", f"{request.url.path}: not served by the RAG agent")

    app = Starlette(
        routes=[
            Route("/ask", ask, methods=["POST"]),
            Route("/{path:path}", not_found, methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
        ]
    )
    return RequestLogMiddleware(
        ProgramsOnly(app, hosts=HOSTS, refuse=_not_a_program),
        logger if logger is not None else JsonLogger(service="rag"),
    )
