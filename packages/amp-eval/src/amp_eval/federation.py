"""The token refresher: Workload Identity Federation for the key proxy.

``amp-wif-token --credential-file PATH`` keeps the key proxy's credential file holding a
short-lived Anthropic access token. It runs in two places, which differ only in where the
identity token comes from:

- **In CI** the identity is the job's, from GitHub's OIDC token endpoint (below).
- **In a cluster** (``deploy/upstream.sh claude``) it is a sidecar of the key proxy, and
  the identity is the pod's own: ``ANTHROPIC_IDENTITY_TOKEN_FILE`` names its projected
  service-account token, which the kubelet replaces before it expires
  (manage-claude/wif-providers/kubernetes).

In CI it follows what Anthropic documents for GitHub Actions (platform.claude.com/docs:
manage-claude/wif-providers/github-actions, manage-claude/wif-reference "Token exchange
request", manage-claude/workload-identity-federation "Token lifetime and refresh"):

1. A fresh GitHub OIDC token from the job's token endpoint: ``GET
   $ACTIONS_ID_TOKEN_REQUEST_URL&audience=https://api.anthropic.com`` with
   ``Authorization: Bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN`` (the job needs
   ``id-token: write``). The JSON answer's ``value`` is the JWT.
2. ``POST https://api.anthropic.com/v1/oauth/token`` with the RFC 7523 grant as JSON:
   ``grant_type`` ``urn:ietf:params:oauth:grant-type:jwt-bearer``, ``assertion`` (the
   JWT), ``federation_rule_id``, ``organization_id`` and, when configured,
   ``service_account_id`` and ``workspace_id``. The answer is an OAuth 2.0 token
   response: ``access_token`` (``sk-ant-oat01-...``, sent as ``Authorization: Bearer``),
   ``token_type``, ``expires_in`` and ``scope``.
3. The token goes into the credential file (mode 0600, replaced atomically, so the key
   proxy never reads half a token), and is replaced 120 seconds before it expires, or at
   half its lifetime when it lives four minutes or less. The minted token lives at most
   twice as long as the GitHub token presented (about five minutes), and GitHub tokens
   carry a ``jti`` that Anthropic accepts only once, so every exchange fetches a new one.
   A failed refresh is retried after five seconds, again with a new GitHub token.

Kubernetes's tokens carry a ``jti`` too, but the kubelet decides when a new one is there.
An identity token that Anthropic answered is therefore never presented again: the
refresher waits for the next one, while the Anthropic token it already has stays valid
(docs/real-claude.md, Lifetimes). One that never got an answer, or only "busy" (429 or
5xx), is presented again. A sidecar does not exit when its first exchange fails: started
again, it would present the same token.

The token is never printed or logged; the log names only events, ``expires_in`` and
``scope``. With ``--actions-mask`` each new token is first registered with the Actions
runner as a secret to mask (``::add-mask::``, a workflow command the runner consumes and
does not show), before anything can use it. The JWT never leaves this process.
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, TextIO, cast

import httpx2

DEFAULT_API_BASE = "https://api.anthropic.com"
AUDIENCE = "https://api.anthropic.com"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
#: Replace a token this long before it expires (Anthropic's SDKs refresh at 120 s).
REFRESH_MARGIN_SECONDS = 120.0
RETRY_SECONDS = 5.0
_TIMEOUT_SECONDS = 30.0

EXIT_FAILED = 1
EXIT_NOT_CONFIGURED = 2


class ExchangeError(Exception):
    """Getting the GitHub token or exchanging it failed. Never carries a token."""

    def __init__(self, step: str, status: int | None, kind: str = "", message: str = "") -> None:
        details = " ".join(part for part in (kind, message) if part)
        super().__init__(
            f"{step} failed"
            + (f" ({status})" if status else "")
            + (f": {details}" if details else "")
        )
        self.step = step
        self.status = status
        self.kind = kind


@dataclass(frozen=True)
class FederationConfig:
    """The federation rule to evaluate; the IDs are not secrets."""

    rule_id: str
    organization_id: str
    service_account_id: str | None = None
    workspace_id: str | None = None
    api_base: str = DEFAULT_API_BASE

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "FederationConfig | None":
        """From Anthropic's variable names; None unless rule and organization are set."""
        rule = env.get("ANTHROPIC_FEDERATION_RULE_ID", "")
        organization = env.get("ANTHROPIC_ORGANIZATION_ID", "")
        if not rule or not organization:
            return None
        return cls(
            rule_id=rule,
            organization_id=organization,
            service_account_id=env.get("ANTHROPIC_SERVICE_ACCOUNT_ID") or None,
            workspace_id=env.get("ANTHROPIC_WORKSPACE_ID") or None,
        )

    def grant(self, assertion: str) -> dict[str, str]:
        body = {
            "grant_type": GRANT_TYPE,
            "assertion": assertion,
            "federation_rule_id": self.rule_id,
            "organization_id": self.organization_id,
        }
        if self.service_account_id:
            body["service_account_id"] = self.service_account_id
        if self.workspace_id:
            body["workspace_id"] = self.workspace_id
        return body


def _error_of(response: httpx2.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        return "", ""
    error = cast(dict[str, Any], body).get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return "", ""
    error = cast(dict[str, Any], error)
    kind, message = error.get("type"), error.get("message")
    return (kind if isinstance(kind, str) else ""), (message if isinstance(message, str) else "")


class IdentityTokenFile:
    """The identity token in ``path``, read again on every call: the kubelet replaces it."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def token(self) -> str:
        try:
            token = self._path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as problem:
            raise ExchangeError("the identity token", None, type(problem).__name__) from None
        if not token:
            raise ExchangeError("the identity token", None, "empty")
        return token


class GitHubOidc:
    """A new GitHub Actions OIDC token for ``audience`` on every call."""

    def __init__(
        self, request_url: str, request_token: str, audience: str, http: httpx2.Client
    ) -> None:
        self._url = (
            request_url
            + ("&" if "?" in request_url else "?")
            + "audience="
            + urllib.parse.quote(audience, safe="")
        )
        self._request_token = request_token
        self._http = http

    def token(self) -> str:
        response = self._http.get(
            self._url, headers={"authorization": f"Bearer {self._request_token}"}
        )
        if response.status_code != 200:
            raise ExchangeError("the GitHub OIDC token request", response.status_code)
        try:
            value = cast(dict[str, Any], response.json()).get("value")
        except (ValueError, AttributeError) as problem:
            raise ExchangeError("the GitHub OIDC token request", 200, "malformed") from problem
        if not isinstance(value, str) or not value:
            raise ExchangeError("the GitHub OIDC token request", 200, "no token in the answer")
        return value


def write_credential(path: Path, token: str) -> None:
    """``token`` into ``path``: a new file with mode 0600, renamed over the old one."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(token + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class TokenRefresher:
    """Keeps ``credential_file`` holding a current Anthropic access token."""

    def __init__(
        self,
        config: FederationConfig,
        *,
        identity: Callable[[], str],
        credential_file: Path,
        http: httpx2.Client,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        log: TextIO = sys.stderr,
        on_token: Callable[[str], None] = lambda token: None,
    ) -> None:
        self._config = config
        self._identity = identity
        self._file = credential_file
        self._http = http
        self._clock = clock
        self._sleep = sleep
        self._log = log
        self._on_token = on_token
        #: The last identity token Anthropic answered for: accepted once, so spent.
        self._spent: str | None = None

    def _event(self, event: str, **fields: object) -> None:
        print(json.dumps({"event": event, **fields}), file=self._log, flush=True)

    def refresh(self) -> float:
        """One exchange; the credential file holds the new token. Returns the seconds
        until the next refresh is due. Raises :class:`ExchangeError`."""
        assertion = self._identity()
        if assertion == self._spent:
            raise ExchangeError("the identity token", None, "not rotated yet")
        url = self._config.api_base.rstrip("/") + "/v1/oauth/token"
        try:
            response = self._http.post(url, json=self._config.grant(assertion))
        except httpx2.HTTPError as problem:
            raise ExchangeError("the token exchange", None, type(problem).__name__) from None
        if response.status_code != 429 and response.status_code < 500:
            self._spent = assertion
        if response.status_code != 200:
            kind, message = _error_of(response)
            raise ExchangeError("the token exchange", response.status_code, kind, message)
        try:
            body = cast(dict[str, Any], response.json())
            token, expires_in = body["access_token"], body["expires_in"]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ExchangeError("the token exchange", 200, "malformed answer") from None
        if not isinstance(token, str) or not token.isascii() or not token.isprintable():
            raise ExchangeError("the token exchange", 200, "malformed token")
        if not isinstance(expires_in, int) or isinstance(expires_in, bool) or expires_in <= 0:
            raise ExchangeError("the token exchange", 200, "malformed expires_in")
        self._on_token(token)
        write_credential(self._file, token)
        scope = body.get("scope")
        self._event(
            "token_refreshed",
            expires_in=expires_in,
            scope=scope if isinstance(scope, str) else None,
        )
        return float(expires_in) - min(REFRESH_MARGIN_SECONDS, expires_in / 2)

    def run(self, stop: Callable[[], bool], *, first_wait: float | None = None) -> None:
        """Refresh until ``stop()``; after a failure, retry soon."""
        if first_wait is not None:
            self._sleep(first_wait)
        while not stop():
            try:
                wait = self.refresh()
            except ExchangeError as problem:
                self._event(
                    "refresh_failed", step=problem.step, status=problem.status, error=problem.kind
                )
                wait = RETRY_SECONDS
            self._sleep(wait)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="amp-wif-token",
        description="Keep the key proxy's credential file holding a federated Anthropic token.",
    )
    parser.add_argument("--credential-file", type=Path, required=True)
    parser.add_argument("--once", action="store_true", help="one exchange, then exit")
    parser.add_argument(
        "--actions-mask",
        action="store_true",
        help="register each token with the GitHub Actions runner as a value to mask",
    )
    args = parser.parse_args(argv)
    config = FederationConfig.from_env(os.environ)
    if config is None:
        print(
            "amp-wif-token: ANTHROPIC_FEDERATION_RULE_ID and ANTHROPIC_ORGANIZATION_ID are "
            "not set: no federation configured",
            file=sys.stderr,
        )
        return EXIT_NOT_CONFIGURED
    identity_file = os.environ.get("ANTHROPIC_IDENTITY_TOKEN_FILE", "")
    request_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    request_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not identity_file and not (request_url and request_token):
        print(
            "amp-wif-token: no identity: neither ANTHROPIC_IDENTITY_TOKEN_FILE nor a GitHub "
            "OIDC token endpoint (in CI the job needs id-token: write)",
            file=sys.stderr,
        )
        return EXIT_NOT_CONFIGURED

    def mask(token: str) -> None:
        print(f"::add-mask::{token}", flush=True)

    stopping = threading.Event()

    def stop(signum: int, frame: FrameType | None) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with httpx2.Client(timeout=_TIMEOUT_SECONDS, trust_env=False) as http:
        identity = (
            IdentityTokenFile(Path(identity_file)).token
            if identity_file
            else GitHubOidc(request_url, request_token, AUDIENCE, http).token
        )
        refresher = TokenRefresher(
            config,
            identity=identity,
            credential_file=args.credential_file,
            http=http,
            sleep=lambda seconds: (stopping.wait(seconds), None)[1],
            on_token=mask if args.actions_mask else lambda token: None,
        )
        if identity_file and not args.once:
            refresher.run(stopping.is_set)
            return 0
        try:
            first_wait = refresher.refresh()
        except ExchangeError as problem:
            print(f"amp-wif-token: {problem}", file=sys.stderr)
            return EXIT_FAILED
        if args.once:
            return 0
        refresher.run(stopping.is_set, first_wait=first_wait)
    return 0


def entrypoint() -> None:
    sys.exit(main())
