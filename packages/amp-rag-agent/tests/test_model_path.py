"""No code path reaches a model except through the PII service.

The agent's only model client is built with the PII service as its base URL and the
agent's service-account token as its only credential: environment variables that would
point the Anthropic SDK elsewhere or give it a key change nothing.
"""

import ast
from pathlib import Path

import httpx
import pytest
from amp_conformance import serve_asgi
from amp_mock_model import Fixture
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.testing import (
    DUMMY_KEY,
    RAG_AGENT_TOKEN,
    Recorder,
    echo_app,
    key_proxy_in_front_of,
    recording,
)
from amp_rag_agent.model import ModelClient
from amp_rag_agent.testing import ServePlatform, answer_tool

SOURCE = Path(__file__).resolve().parents[1] / "src" / "amp_rag_agent"
REPOSITORY = Path(__file__).resolve().parents[3]
QUESTION = "Welche Stelle hat die Kennziffer 2026-3245?"
REPLY = answer_tool("Data Engineer (m/w/d).", [("de-021", "Kennziffer: 2026-3245")])


def test_environment_variables_cannot_open_a_second_path_to_the_model(
    serve_platform: ServePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    trap_received = Recorder()
    with serve_asgi(recording(echo_app(), trap_received)) as trap:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", trap)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-secret-0000")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "dummy-secret-0000")
        monkeypatch.setenv("ANTHROPIC_PROFILE", "dummy-profile")
        with serve_platform([Fixture(when=QUESTION, content=REPLY)]) as platform:
            answer = httpx.post(
                f"{platform.url}/ask", json={"question": QUESTION, "session": "chat-path-01"}
            )

    assert answer.status_code == 200
    assert answer.json()["refused"] is False
    assert trap_received.bodies == []
    model_calls = [
        headers
        for body, headers in zip(
            platform.pii_received.bodies, platform.pii_received.headers, strict=True
        )
        if "messages" in body and "model" in body
    ]
    assert len(model_calls) == 1
    (headers,) = model_calls
    assert headers["authorization"] == f"Bearer {RAG_AGENT_TOKEN}"
    assert headers["x-amp-session"] == "chat-path-01"
    assert "x-api-key" not in headers
    assert "dummy-secret-0000" not in platform.pii_received.text()


@pytest.mark.parametrize("url", ["", "api.anthropic.com", "file:///tmp/socket"])
def test_the_model_client_needs_an_http_url_for_the_pii_service(url: str) -> None:
    with pytest.raises(ValueError, match="PII service URL"):
        ModelClient(url, token=lambda: RAG_AGENT_TOKEN, model="claude-haiku-5-5")


def _calls(tree: ast.AST) -> list[tuple[str, ast.Call]]:
    found: list[tuple[str, ast.Call]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            found.append((name, node))
    return found


def test_the_anthropic_sdk_is_used_in_one_module_only_with_an_explicit_base_url() -> None:
    clients: list[str] = []
    for path in sorted(SOURCE.rglob("*.py")):
        text = path.read_text()
        assert "anthropic.com" not in text, path
        for name, call in _calls(ast.parse(text)):
            if name.split(".")[-1] in {"Anthropic", "AsyncAnthropic", "AnthropicBedrock"}:
                clients.append(path.name)
                keywords = {k.arg for k in call.keywords}
                assert {"base_url", "auth_token"} <= keywords, path
                assert any(
                    k.arg == "open_telemetry" and ast.unparse(k.value) == "False"
                    for k in call.keywords
                ), path
        if path.name != "model.py":
            assert "import anthropic\n" not in text, path
    assert clients == ["model.py"]


def test_the_model_path_runs_through_the_pii_service_and_the_key_proxy(
    serve_platform: ServePlatform, tmp_path: Path
) -> None:
    # The mock behind the key proxy answers only with the key proxy's credential.
    mock_received = Recorder()
    mock = recording(
        create_mock_app([Fixture(when=QUESTION, content=REPLY)], api_key=DUMMY_KEY),
        mock_received,
    )
    with (
        serve_asgi(mock) as mock_url,
        key_proxy_in_front_of(mock_url, REPOSITORY, tmp_path) as key_proxy_url,
        serve_platform(upstream=key_proxy_url) as platform,
    ):
        answer = httpx.post(
            f"{platform.url}/ask",
            json={"question": QUESTION, "session": "chat-path-02"},
            timeout=60,
        )

    assert answer.status_code == 200, answer.text
    assert answer.json()["citations"][0]["posting_id"] == "de-021"
    (headers,) = mock_received.headers
    assert headers["x-api-key"] == DUMMY_KEY
    assert "authorization" not in headers  # the agent's token stays at the PII service
    assert "x-amp-session" not in headers
