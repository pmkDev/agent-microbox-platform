"""Caller authentication: who is calling, and which kind of session it may name.

Forwarders present their pod's projected, audience-bound service-account token; the RAG
agent presents its own in-cluster service-account token. In the cluster a
:class:`TokenReviewVerifier` asks the Kubernetes API whether the token is valid for the
PII service's audience and maps the service account to a caller kind. A
:class:`SharedTokenVerifier` accepts the one token of a container backend's Worker, which
has no service account: on Cloudflare Containers, in the live demo, the token the demo's
Worker gave the container when it started it (the RAG agent's kind); in local lite mode the
token ./setup generated for the Worker under ``wrangler dev`` (the forwarder's kind), next
to TokenReview for everyone else (:class:`AnyOfVerifier`). T1 tests use a
:class:`StaticVerifier` with dummy tokens.
"""

import hmac
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast

import httpx

CallerKind = Literal["forwarder", "rag-agent", "sandbox-service"]


@dataclass(frozen=True)
class Caller:
    """An authenticated caller: its identity (a service-account user name) and kind.

    A forwarder names its session with ``X-Run-Id``; the RAG agent with ``X-Amp-Session``,
    and it may name a visitor with ``X-Amp-Visitor``. The sandbox service has no session:
    it only collects the runs' logs.
    """

    principal: str
    kind: CallerKind


class Verifier(Protocol):
    """Verifies a bearer token. None means the caller is not authenticated."""

    async def verify(self, token: str) -> Caller | None: ...


class StaticVerifier:
    """A fixed table of tokens, for tests."""

    def __init__(self, callers: Mapping[str, Caller]) -> None:
        self._callers = dict(callers)

    async def verify(self, token: str) -> Caller | None:
        return self._callers.get(token)


class SharedTokenVerifier:
    """One caller, a container backend's Worker, known by a token it shares with this service.

    - ``kind="rag-agent"`` (the live demo): the Worker makes a random token each time it
      starts the PII service's container and passes it in the container's environment; the
      Worker is the only one that can reach the container. It calls as the RAG agent does:
      a chat session per visitor run, and ``/amp/v1/pseudonymize`` for what the model saw.
    - ``kind="forwarder"`` (local lite mode): ./setup generates the token once, keeps it in
      a cluster Secret and gives it to the Worker under ``wrangler dev``, which calls as a
      run's forwarder does: ``X-Run-Id`` names the run, and the pseudonymize endpoint is
      refused.

    Each kind has its own principal, so its sessions never meet another caller's.
    Compared in constant time.
    """

    PRINCIPALS: Mapping[CallerKind, str] = {
        "rag-agent": "live-demo-worker",
        "forwarder": "lite-mode-worker",
    }

    def __init__(self, token: str, *, kind: CallerKind = "rag-agent") -> None:
        if len(token) < 32:
            raise ValueError("the shared token must be at least 32 characters")
        self._token = token.encode()
        self._caller = Caller(principal=self.PRINCIPALS[kind], kind=kind)

    async def verify(self, token: str) -> Caller | None:
        if hmac.compare_digest(token.encode(), self._token):
            return self._caller
        return None


class AnyOfVerifier:
    """Asks each verifier in turn; the first that knows the token names the caller."""

    def __init__(self, verifiers: Sequence[Verifier]) -> None:
        self._verifiers = list(verifiers)

    async def verify(self, token: str) -> Caller | None:
        for verifier in self._verifiers:
            caller = await verifier.verify(token)
            if caller is not None:
                return caller
        return None


class TokenReviewVerifier:
    """Verifies service-account tokens with the Kubernetes TokenReview API.

    A token is accepted only if the API server says it is authenticated *for*
    ``audience`` (projected tokens are audience-bound), and its user is one of the
    service accounts in ``callers``, which maps user names such as
    ``system:serviceaccount:amp-runs:forwarder`` to a caller kind. The PII service's own
    token (``token_file``) is read for every review, so a rotated token is picked up.
    Any error, timeout or unexpected answer means "not authenticated".
    """

    def __init__(
        self,
        *,
        api_server: str,
        audience: str,
        callers: Mapping[str, CallerKind],
        token_file: Path,
        ca_file: Path | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._audience = audience
        self._callers = dict(callers)
        self._token_file = token_file
        verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(ca_file)) if ca_file is not None else True
        )
        self._http = httpx.AsyncClient(
            base_url=api_server, verify=verify, timeout=timeout_seconds, trust_env=False
        )

    async def verify(self, token: str) -> Caller | None:
        review = {
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenReview",
            "spec": {"token": token, "audiences": [self._audience]},
        }
        try:
            own_token = self._token_file.read_text().strip()
            response = await self._http.post(
                "/apis/authentication.k8s.io/v1/tokenreviews",
                json=review,
                headers={"authorization": f"Bearer {own_token}"},
            )
            if response.status_code != 201 and response.status_code != 200:
                return None
            answer = response.json()
        except (OSError, httpx.HTTPError, ValueError):
            return None
        return self._caller_from(answer)

    def _caller_from(self, answer: object) -> Caller | None:
        if not isinstance(answer, dict):
            return None
        status = cast(dict[str, object], answer).get("status")
        if not isinstance(status, dict):
            return None
        status = cast(dict[str, object], status)
        audiences = status.get("audiences")
        user = status.get("user")
        if status.get("authenticated") is not True or not isinstance(user, dict):
            return None
        if not isinstance(audiences, list) or self._audience not in cast(list[object], audiences):
            return None
        username = cast(dict[str, object], user).get("username")
        if not isinstance(username, str) or username not in self._callers:
            return None
        return Caller(principal=username, kind=self._callers[username])

    async def aclose(self) -> None:
        await self._http.aclose()
