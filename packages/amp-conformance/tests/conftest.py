"""Test hops: a pass-through proxy that can be told to tamper with what it forwards."""

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import httpx
import pytest
from amp_conformance import serve_asgi
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

# Response headers a hop passes back; everything else is hop-local.
_PASSED_BACK = ("content-type", "request-id", "retry-after", "cache-control")


def proxy_app(
    upstream: str,
    *,
    rewrite_body: Callable[[bytes], bytes] = lambda body: body,
    drop_request_headers: tuple[str, ...] = (),
    drop_response_headers: tuple[str, ...] = (),
    status: int | None = None,
) -> Starlette:
    """A buffering hop that forwards every request to ``upstream``."""

    async def forward(request: Request) -> Response:
        headers = {
            name: value
            for name, value in request.headers.items()
            if name not in ("host", "content-length", *drop_request_headers)
        }
        async with httpx.AsyncClient(base_url=upstream, timeout=30) as client:
            answer = await client.request(
                request.method, request.url.path, content=await request.body(), headers=headers
            )
        passed = {
            name: answer.headers[name]
            for name in _PASSED_BACK
            if name in answer.headers and name not in drop_response_headers
        }
        return Response(
            rewrite_body(answer.content),
            status_code=status or answer.status_code,
            headers=passed,
        )

    return Starlette(routes=[Route("/{path:path}", forward, methods=["GET", "POST"])])


@contextmanager
def serve_proxy(upstream: str, **tamper: Any) -> Generator[str]:
    with serve_asgi(proxy_app(upstream, **tamper)) as url:
        yield url


@pytest.fixture(scope="session")
def hop() -> Callable[..., AbstractContextManager[str]]:
    """``hop(upstream, **tamper)`` serves a proxy hop in front of ``upstream``, yielding its URL."""
    return serve_proxy
