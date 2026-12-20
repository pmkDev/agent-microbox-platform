"""Service-account tokens verified with the Kubernetes TokenReview API (a fake API server)."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from amp_conformance import serve_asgi
from amp_pii_service.auth import Caller, TokenReviewVerifier
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

AUDIENCE = "amp-pii-service"
OWN_TOKEN = "dummy-pii-service-token-0000"  # noqa: S105 - a dummy test token
FORWARDER_SA = "system:serviceaccount:amp-runs:forwarder"
RAG_AGENT_SA = "system:serviceaccount:amp:rag-agent"

#: What the fake API server says about each token it is asked to review.
REVIEWS: dict[str, dict[str, Any]] = {
    "dummy-forwarder-0000": {
        "authenticated": True,
        "audiences": [AUDIENCE],
        "user": {"username": FORWARDER_SA},
    },
    "dummy-rag-agent-0000": {
        "authenticated": True,
        "audiences": [AUDIENCE],
        "user": {"username": RAG_AGENT_SA},
    },
    "dummy-other-audience-0000": {
        "authenticated": True,
        "audiences": ["some-other-service"],
        "user": {"username": FORWARDER_SA},
    },
    "dummy-unknown-account-0000": {
        "authenticated": True,
        "audiences": [AUDIENCE],
        "user": {"username": "system:serviceaccount:default:default"},
    },
    "dummy-expired-0000": {"authenticated": False, "error": "token has expired"},
}


@pytest.fixture
def api_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    seen: list[dict[str, Any]] = []

    async def review(request: Request) -> JSONResponse:
        body = await request.json()
        seen.append({"authorization": request.headers.get("authorization"), "body": body})
        if request.headers.get("authorization") != f"Bearer {OWN_TOKEN}":
            return JSONResponse({"kind": "Status", "code": 401}, status_code=401)
        token = body["spec"]["token"]
        if token == "dummy-server-error-0000":  # noqa: S105 - a dummy test token
            return JSONResponse({"kind": "Status", "code": 500}, status_code=500)
        return JSONResponse(
            {**body, "status": REVIEWS.get(token, {"authenticated": False})}, status_code=201
        )

    app = Starlette(
        routes=[Route("/apis/authentication.k8s.io/v1/tokenreviews", review, methods=["POST"])]
    )
    with serve_asgi(app) as url:
        yield url, seen


def verify(url: str, token_file: Path, token: str) -> Caller | None:
    verifier = TokenReviewVerifier(
        api_server=url,
        audience=AUDIENCE,
        callers={FORWARDER_SA: "forwarder", RAG_AGENT_SA: "rag-agent"},
        token_file=token_file,
    )

    async def run() -> Caller | None:
        try:
            return await verifier.verify(token)
        finally:
            await verifier.aclose()

    return asyncio.run(run())


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text(f"{OWN_TOKEN}\n")
    return path


def test_a_reviewed_token_of_a_known_service_account_is_a_caller(
    api_server: tuple[str, list[dict[str, Any]]], token_file: Path
) -> None:
    url, seen = api_server

    assert verify(url, token_file, "dummy-forwarder-0000") == Caller(FORWARDER_SA, "forwarder")
    assert verify(url, token_file, "dummy-rag-agent-0000") == Caller(RAG_AGENT_SA, "rag-agent")
    # The review asks for the PII service's audience and authenticates with its own token.
    assert seen[0]["body"]["spec"] == {"token": "dummy-forwarder-0000", "audiences": [AUDIENCE]}
    assert seen[0]["authorization"] == f"Bearer {OWN_TOKEN}"


@pytest.mark.parametrize(
    "token",
    [
        "dummy-other-audience-0000",
        "dummy-unknown-account-0000",
        "dummy-expired-0000",
        "dummy-never-issued-0000",
        "dummy-server-error-0000",
    ],
)
def test_anything_else_is_not_authenticated(
    api_server: tuple[str, list[dict[str, Any]]], token_file: Path, token: str
) -> None:
    url, _ = api_server

    assert verify(url, token_file, token) is None


def test_an_unreachable_api_server_or_a_missing_own_token_is_not_authenticated(
    api_server: tuple[str, list[dict[str, Any]]], tmp_path: Path, token_file: Path
) -> None:
    url, _ = api_server

    assert verify("http://127.0.0.1:9", token_file, "dummy-forwarder-0000") is None
    assert verify(url, tmp_path / "missing", "dummy-forwarder-0000") is None


def test_a_rotated_own_token_is_read_for_the_next_review(
    api_server: tuple[str, list[dict[str, Any]]], token_file: Path
) -> None:
    url, _ = api_server
    verifier = TokenReviewVerifier(
        api_server=url,
        audience=AUDIENCE,
        callers={FORWARDER_SA: "forwarder"},
        token_file=token_file,
    )

    async def run() -> tuple[Caller | None, Caller | None]:
        token_file.write_text("dummy-stale-token-0000")
        before = await verifier.verify("dummy-forwarder-0000")
        token_file.write_text(OWN_TOKEN)
        after = await verifier.verify("dummy-forwarder-0000")
        await verifier.aclose()
        return before, after

    assert asyncio.run(run()) == (None, Caller(FORWARDER_SA, "forwarder"))
