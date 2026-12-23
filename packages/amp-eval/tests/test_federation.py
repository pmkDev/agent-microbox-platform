"""The token refresher: GitHub's OIDC token exchanged for a short-lived Anthropic token.

Anthropic's documented Workload Identity Federation exchange (``POST /v1/oauth/token``,
the RFC 7523 ``jwt-bearer`` grant) and GitHub's OIDC token endpoint are fakes here,
behind an HTTP mock transport; the clock and the sleep are fakes too. The refresher's
only output is the key proxy's credential file.

On a local cluster the identity is the pod's own service-account token, a file the kubelet
rotates (docs/real-claude.md).
"""

import io
import json
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest
from amp_eval.federation import (
    ExchangeError,
    FederationConfig,
    GitHubOidc,
    IdentityTokenFile,
    TokenRefresher,
)

RULE = "fdrl_dummy0000"
ORG = "00000000-0000-0000-0000-000000000000"
ACCOUNT = "svac_dummy0000"
WORKSPACE = "wrkspc_dummy0000"
OIDC_URL = "https://actions.example.invalid/token?api-version=2.0"


@dataclass
class Fakes:
    """GitHub's OIDC endpoint and Anthropic's token endpoint, with what they received."""

    expires_in: int = 600
    exchange_status: list[int] = field(default_factory=lambda: [])
    oidc_calls: list[httpx2.Request] = field(default_factory=lambda: [])
    exchanges: list[dict[str, Any]] = field(default_factory=lambda: [])

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "actions.example.invalid":
            self.oidc_calls.append(request)
            return httpx2.Response(200, json={"value": f"jwt-dummy-{len(self.oidc_calls)}"})
        assert request.url.path == "/v1/oauth/token"
        body = json.loads(request.content)
        self.exchanges.append(body)
        status = self.exchange_status.pop(0) if self.exchange_status else 200
        if status != 200:
            return httpx2.Response(
                status,
                json={
                    "type": "error",
                    "error": {"type": "authentication_error", "message": "Authentication failed"},
                },
            )
        return httpx2.Response(
            200,
            json={
                "access_token": f"sk-ant-oat01-dummy-{len(self.exchanges):04d}",
                "token_type": "Bearer",
                "expires_in": self.expires_in,
                "scope": "workspace:developer",
            },
        )

    def http(self) -> httpx2.Client:
        return httpx2.Client(transport=httpx2.MockTransport(self.handler))


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def config(**overrides: Any) -> FederationConfig:
    values: dict[str, Any] = {
        "rule_id": RULE,
        "organization_id": ORG,
        "service_account_id": ACCOUNT,
        "workspace_id": WORKSPACE,
    }
    values.update(overrides)
    return FederationConfig(**values)


def refresher(fakes: Fakes, credential: Path, time: FakeTime, **kwargs: Any) -> TokenRefresher:
    http = fakes.http()
    oidc = GitHubOidc(OIDC_URL, "dummy-request-token-0000", "https://api.anthropic.com", http)
    return TokenRefresher(
        config(**kwargs.pop("config", {})),
        identity=oidc.token,
        credential_file=credential,
        http=http,
        clock=time.clock,
        sleep=time.sleep,
        log=kwargs.pop("log", io.StringIO()),
        **kwargs,
    )


def test_exchanges_a_fresh_github_oidc_token_as_documented(tmp_path: Path) -> None:
    fakes, credential = Fakes(), tmp_path / "credential"
    refresher(fakes, credential, FakeTime()).refresh()

    (oidc,) = fakes.oidc_calls
    assert oidc.headers["authorization"] == "Bearer dummy-request-token-0000"
    assert oidc.url.params["audience"] == "https://api.anthropic.com"
    assert oidc.url.params["api-version"] == "2.0"
    assert fakes.exchanges == [
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": "jwt-dummy-1",
            "federation_rule_id": RULE,
            "organization_id": ORG,
            "service_account_id": ACCOUNT,
            "workspace_id": WORKSPACE,
        }
    ]
    assert credential.read_text() == "sk-ant-oat01-dummy-0001\n"
    assert stat.S_IMODE(credential.stat().st_mode) == 0o600


def test_the_optional_ids_are_left_out_when_not_configured(tmp_path: Path) -> None:
    fakes = Fakes()
    refresher(
        fakes,
        tmp_path / "credential",
        FakeTime(),
        config={"service_account_id": None, "workspace_id": None},
    ).refresh()
    assert set(fakes.exchanges[0]) == {
        "grant_type",
        "assertion",
        "federation_rule_id",
        "organization_id",
    }


def test_refreshes_before_expiry_with_a_new_identity_token_each_time(tmp_path: Path) -> None:
    fakes, credential, time = Fakes(expires_in=600), tmp_path / "credential", FakeTime()
    refreshes = iter(range(3))
    refresher(fakes, credential, time).run(stop=lambda: next(refreshes, None) is None)

    # A GitHub token is single-use (its jti): every exchange presents a new one.
    assert [e["assertion"] for e in fakes.exchanges] == [
        "jwt-dummy-1",
        "jwt-dummy-2",
        "jwt-dummy-3",
    ]
    # 600 s tokens are replaced 120 s before they expire.
    assert time.slept[:2] == [480.0, 480.0]
    assert credential.read_text() == "sk-ant-oat01-dummy-0003\n"
    assert list(tmp_path.iterdir()) == [credential]  # replaced in place, nothing left over


def test_a_short_lived_token_is_replaced_at_half_its_lifetime(tmp_path: Path) -> None:
    fakes, time = Fakes(expires_in=60), FakeTime()
    refreshes = iter(range(2))
    refresher(fakes, tmp_path / "credential", time).run(stop=lambda: next(refreshes, None) is None)
    assert time.slept[0] == 30.0


def test_a_denied_exchange_writes_nothing_and_says_why_without_the_assertion(
    tmp_path: Path,
) -> None:
    fakes, credential, log = Fakes(exchange_status=[401]), tmp_path / "credential", io.StringIO()
    with pytest.raises(ExchangeError) as raised:
        refresher(fakes, credential, FakeTime(), log=log).refresh()
    assert raised.value.status == 401
    assert "authentication_error" in str(raised.value)
    assert "jwt-dummy" not in str(raised.value)
    assert not credential.exists()


def test_after_a_failed_refresh_it_retries_with_a_new_identity_token(tmp_path: Path) -> None:
    fakes = Fakes(exchange_status=[200, 503, 200])
    credential, time = tmp_path / "credential", FakeTime()
    refreshes = iter(range(3))
    refresher(fakes, credential, time).run(stop=lambda: next(refreshes, None) is None)
    assert [e["assertion"] for e in fakes.exchanges] == [
        "jwt-dummy-1",
        "jwt-dummy-2",
        "jwt-dummy-3",
    ]
    assert time.slept[1] == 5.0
    assert credential.read_text() == "sk-ant-oat01-dummy-0003\n"


def test_the_token_is_never_logged_and_is_masked_before_it_is_used(tmp_path: Path) -> None:
    fakes, credential, log = Fakes(), tmp_path / "credential", io.StringIO()
    order: list[str] = []

    def mask(token: str) -> None:
        order.append("masked" if not credential.exists() else "masked too late")

    refresher(fakes, credential, FakeTime(), log=log, on_token=mask).refresh()
    assert order == ["masked"]
    lines = [json.loads(line) for line in log.getvalue().splitlines()]
    assert lines == [
        {"event": "token_refreshed", "expires_in": 600, "scope": "workspace:developer"}
    ]
    assert "sk-ant" not in log.getvalue()
    assert "jwt-dummy" not in log.getvalue()


def test_the_federation_is_configured_only_with_rule_and_organization() -> None:
    assert FederationConfig.from_env({}) is None
    assert FederationConfig.from_env({"ANTHROPIC_FEDERATION_RULE_ID": RULE}) is None
    assert FederationConfig.from_env(
        {"ANTHROPIC_FEDERATION_RULE_ID": RULE, "ANTHROPIC_ORGANIZATION_ID": ORG}
    ) == FederationConfig(RULE, ORG, None, None)
    assert FederationConfig.from_env(
        {
            "ANTHROPIC_FEDERATION_RULE_ID": RULE,
            "ANTHROPIC_ORGANIZATION_ID": ORG,
            "ANTHROPIC_SERVICE_ACCOUNT_ID": "",
            "ANTHROPIC_WORKSPACE_ID": WORKSPACE,
        }
    ) == FederationConfig(RULE, ORG, None, WORKSPACE)


def cluster_refresher(
    fakes: Fakes, identity: Path, credential: Path, time: FakeTime, log: io.StringIO | None = None
) -> TokenRefresher:
    """The refresher as the key proxy's pod runs it, with the pod's projected token."""
    return TokenRefresher(
        config(),
        identity=IdentityTokenFile(identity).token,
        credential_file=credential,
        http=fakes.http(),
        clock=time.clock,
        sleep=time.sleep,
        log=log if log is not None else io.StringIO(),
    )


def test_the_clusters_identity_token_is_exchanged_and_read_again_after_its_rotation(
    tmp_path: Path,
) -> None:
    fakes, time = Fakes(), FakeTime()
    identity, credential = tmp_path / "token", tmp_path / "credential"
    identity.write_text("jwt-cluster-1\n")
    refresher = cluster_refresher(fakes, identity, credential, time)

    refresher.refresh()
    identity.write_text("jwt-cluster-2\n")
    refresher.refresh()

    assert [e["assertion"] for e in fakes.exchanges] == ["jwt-cluster-1", "jwt-cluster-2"]
    assert credential.read_text() == "sk-ant-oat01-dummy-0002\n"


def test_an_identity_token_anthropic_answered_is_not_presented_again(tmp_path: Path) -> None:
    # Anthropic accepts each identity token once; the kubelet replaces the file later.
    fakes, time, log = Fakes(), FakeTime(), io.StringIO()
    identity, credential = tmp_path / "token", tmp_path / "credential"
    identity.write_text("jwt-cluster-1")
    refreshes = iter(range(3))
    cluster_refresher(fakes, identity, credential, time, log).run(
        stop=lambda: next(refreshes, None) is None
    )

    assert [e["assertion"] for e in fakes.exchanges] == ["jwt-cluster-1"]
    assert time.slept == [480.0, 5.0, 5.0]
    assert credential.read_text() == "sk-ant-oat01-dummy-0001\n"
    assert json.loads(log.getvalue().splitlines()[-1]) == {
        "event": "refresh_failed",
        "step": "the identity token",
        "status": None,
        "error": "not rotated yet",
    }


def test_a_refused_identity_token_is_not_presented_again_either(tmp_path: Path) -> None:
    fakes, identity = Fakes(exchange_status=[401]), tmp_path / "token"
    identity.write_text("jwt-cluster-1")
    refreshes = iter(range(3))
    cluster_refresher(fakes, identity, tmp_path / "credential", FakeTime()).run(
        stop=lambda: next(refreshes, None) is None
    )
    assert len(fakes.exchanges) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_an_identity_token_is_presented_again_when_anthropic_was_busy(
    tmp_path: Path, status: int
) -> None:
    fakes, identity = Fakes(exchange_status=[status, 200]), tmp_path / "token"
    identity.write_text("jwt-cluster-1")
    refreshes = iter(range(2))
    cluster_refresher(fakes, identity, tmp_path / "credential", FakeTime()).run(
        stop=lambda: next(refreshes, None) is None
    )
    assert [e["assertion"] for e in fakes.exchanges] == ["jwt-cluster-1", "jwt-cluster-1"]


def test_an_identity_token_is_presented_again_when_anthropic_was_unreachable(
    tmp_path: Path,
) -> None:
    attempts: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        attempts.append(json.loads(request.content)["assertion"])
        raise httpx2.ConnectError("no route", request=request)

    identity = tmp_path / "token"
    identity.write_text("jwt-cluster-1")
    refreshes = iter(range(2))
    TokenRefresher(
        config(),
        identity=IdentityTokenFile(identity).token,
        credential_file=tmp_path / "credential",
        http=httpx2.Client(transport=httpx2.MockTransport(handler)),
        sleep=FakeTime().sleep,
        log=io.StringIO(),
    ).run(stop=lambda: next(refreshes, None) is None)
    assert attempts == ["jwt-cluster-1", "jwt-cluster-1"]


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_a_missing_or_empty_identity_token_is_a_failed_refresh(
    tmp_path: Path, content: str | None
) -> None:
    identity = tmp_path / "token"
    if content is not None:
        identity.write_text(content)
    fakes = Fakes()
    with pytest.raises(ExchangeError, match="the identity token"):
        cluster_refresher(fakes, identity, tmp_path / "credential", FakeTime()).refresh()
    assert fakes.exchanges == []


def test_the_refresher_loads_without_the_evals_dependencies() -> None:
    # The CLI image runs it in the key proxy's pod with amp-eval's code but none of its
    # dependencies (packages/amp-cli/Dockerfile): only httpx2 is there.
    code = (
        "import sys\n"
        "class Refuse:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in {'anthropic', 'langfuse', 'spacy', 'presidio_analyzer',"
        " 'amp_pii_service', 'amp_rag_agent', 'amp_mock_model', 'amp_corpus'}:\n"
        "            raise ImportError(name)\n"
        "sys.meta_path.insert(0, Refuse())\n"
        "import amp_eval.federation\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
