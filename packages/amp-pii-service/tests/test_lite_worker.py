"""The PII service in lite mode: the container backend's Worker calls it as a forwarder.

Locally the Worker runs under ``wrangler dev`` on the node, outside k3s, and has no
service-account token. It authenticates with a token ./setup generates (``--worker-token-env``
with ``--worker-kind forwarder``) and names the run with ``X-Run-Id``, as a run's forwarder
does in full mode; forwarder pods and the RAG agent keep authenticating with TokenReview
(ADR-0002, ADR-0014).
"""

import asyncio
from typing import Any

import httpx
import pytest
from amp_pii_service.auth import AnyOfVerifier, Caller, SharedTokenVerifier
from amp_pii_service.detection import Detector
from amp_pii_service.models import default_models_dir
from amp_pii_service.server import build
from amp_pii_service.testing import (
    API_VERSION,
    FORWARDER_TOKEN,
    Recorder,
    ServePii,
    forwarder_headers,
    static_verifier,
)

WORKER_TOKEN = "dummy-lite-worker-token-0000-0000-0000"  # noqa: S105 - a dummy

_LITE_ARGS = [
    "--upstream",
    "http://amp-key-proxy.amp.svc:8080",
    "--store",
    "memory",
    "--forwarder-account",
    "system:serviceaccount:amp-runs:forwarder",
    "--rag-agent-account",
    "system:serviceaccount:amp:amp-rag-agent",
    "--worker-token-env",
    "AMP_PII_WORKER_TOKEN",
    "--worker-kind",
    "forwarder",
    "--models-dir",
    str(default_models_dir()),
]


def worker_headers(run_id: str, token: str = WORKER_TOKEN) -> dict[str, str]:
    return {
        "authorization": f"Bearer {token}",
        "x-run-id": run_id,
        "anthropic-version": API_VERSION,
    }


def ask(text: str) -> dict[str, Any]:
    return {
        "model": "claude-haiku-5-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": text}],
    }


def lite_verifier() -> AnyOfVerifier:
    return AnyOfVerifier([SharedTokenVerifier(WORKER_TOKEN, kind="forwarder"), static_verifier()])


def test_the_lite_configuration_joins_the_worker_token_to_the_service_accounts(
    detector: Detector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", WORKER_TOKEN)
    app, args, _ = build(_LITE_ARGS)
    assert app is not None
    assert args.worker_kind == "forwarder"
    assert WORKER_TOKEN not in " ".join(_LITE_ARGS), "the token is never on the command line"


def test_the_worker_kind_is_the_rag_agent_by_default_as_the_live_demo_needs(
    detector: Detector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", WORKER_TOKEN)
    demo = ["--upstream", "https://api.anthropic.com", "--store", "memory"]
    _, args, _ = build(
        [
            *demo,
            "--worker-token-env",
            "AMP_PII_WORKER_TOKEN",
            "--models-dir",
            str(default_models_dir()),
        ]
    )
    assert args.worker_kind == "rag-agent"


def test_an_unknown_worker_kind_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", WORKER_TOKEN)
    with pytest.raises(SystemExit):
        build([*_LITE_ARGS[:-4], "--worker-kind", "key-proxy", *_LITE_ARGS[-2:]])
    assert "--worker-kind" in capsys.readouterr().err


def test_the_lite_configuration_refuses_to_start_without_a_strong_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", "dummy-short-0000")
    with pytest.raises(SystemExit):
        build(_LITE_ARGS)
    assert "at least 32 characters" in capsys.readouterr().err


def test_the_worker_as_a_forwarder_is_its_own_principal() -> None:
    caller = asyncio.run(SharedTokenVerifier(WORKER_TOKEN, kind="forwarder").verify(WORKER_TOKEN))
    assert caller is not None
    assert (caller.principal, caller.kind) == ("lite-mode-worker", "forwarder")


def test_any_of_verifier_asks_each_in_turn_and_accepts_the_first_answer() -> None:
    verifier = lite_verifier()
    worker = asyncio.run(verifier.verify(WORKER_TOKEN))
    pod = asyncio.run(verifier.verify(FORWARDER_TOKEN))
    assert worker is not None
    assert worker.principal == "lite-mode-worker"
    assert pod is not None
    assert pod.principal == "system:serviceaccount:amp-runs:forwarder"
    assert asyncio.run(verifier.verify("dummy-unknown-token-0000")) is None
    assert asyncio.run(verifier.verify("")) is None


def test_a_service_account_token_is_never_compared_as_the_worker_token_and_vice_versa() -> None:
    # The Worker's token goes to TokenReview only if it is not the Worker's: a real
    # service-account token (a JWT) cannot equal it, and the Worker's never leaves.
    reviewed: list[str] = []

    class Recording:
        async def verify(self, token: str) -> Caller | None:
            reviewed.append(token)
            return None

    verifier = AnyOfVerifier([SharedTokenVerifier(WORKER_TOKEN, kind="forwarder"), Recording()])
    asyncio.run(verifier.verify(WORKER_TOKEN))
    asyncio.run(verifier.verify("eyJ.dummy.0000"))
    assert reviewed == ["eyJ.dummy.0000"]


def test_the_worker_names_its_run_with_x_run_id_and_reaches_the_upstream(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, recorder = echo_upstream
    with serve_pii(upstream, verifier=lite_verifier()) as pii:
        answer = httpx.post(
            f"{pii}/v1/messages",
            headers=worker_headers("20261220T120000Z-0123456789abcdef"),
            json=ask("Echo: Bitte an Erika Mustermann weiterleiten."),
            timeout=30,
        )
        session_only = httpx.post(
            f"{pii}/v1/messages",
            headers={**worker_headers("x"), "x-run-id": "", "x-amp-session": "chat-1"},
            json=ask("hello"),
            timeout=30,
        )
    assert answer.status_code == 200, answer.text
    assert "Erika Mustermann" in answer.text, "re-identified on the way back"
    assert len(recorder.bodies) == 1
    assert "Erika Mustermann" not in recorder.text(), "the upstream sees pseudonyms only"
    assert WORKER_TOKEN not in recorder.text(), "the Worker's token never leaves"
    assert session_only.status_code == 400, "a forwarder names its session with X-Run-Id"


def test_the_worker_may_not_use_the_rag_agents_pseudonymize_endpoint(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, _ = echo_upstream
    with serve_pii(upstream, verifier=lite_verifier()) as pii:
        answer = httpx.post(
            f"{pii}/amp/v1/pseudonymize",
            headers=worker_headers("run-1"),
            json={"texts": ["Erika Mustermann"]},
            timeout=30,
        )
    assert answer.status_code == 403


def test_the_workers_runs_and_a_forwarder_pods_runs_never_share_a_mapping(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    # Same run id, two callers: two sessions, so two different pseudonyms.
    upstream, recorder = echo_upstream
    with serve_pii(upstream, verifier=lite_verifier()) as pii:
        for headers in (worker_headers("run-1"), forwarder_headers("run-1")):
            answer = httpx.post(
                f"{pii}/v1/messages", headers=headers, json=ask("Erika Mustermann"), timeout=30
            )
            assert answer.status_code == 200, answer.text
    first, second = (str(body) for body in recorder.bodies)
    assert first != second
