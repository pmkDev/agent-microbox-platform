"""``amp-rag-agent``: configuration from arguments and the environment."""

from pathlib import Path

import pytest
from amp_rag_agent.server import build, tracer_from
from amp_rag_agent.tracing import LangfuseTracer, NullTracer


def test_the_pii_service_and_the_token_file_are_required() -> None:
    with pytest.raises(SystemExit):
        build(["--token-file", "/var/run/secrets/token"], {})
    with pytest.raises(SystemExit):
        build(["--pii-service", "http://pii:8080"], {})


def test_the_pii_service_must_be_an_http_url(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("dummy-rag-agent-token-0000\n")
    with pytest.raises(ValueError, match="PII service URL"):
        build(["--pii-service", "pii:8080", "--token-file", str(token)], {})


def test_traces_go_to_langfuse_only_when_it_is_configured() -> None:
    configured = {
        "LANGFUSE_PUBLIC_KEY": "pk-lf-dummy-server-0000",
        "LANGFUSE_SECRET_KEY": "sk-lf-dummy-0000",
        "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
    }
    langfuse = tracer_from(configured)
    assert isinstance(langfuse, LangfuseTracer)
    langfuse.shutdown()
    assert isinstance(tracer_from({**configured, "LANGFUSE_SECRET_KEY": ""}), NullTracer)
    assert isinstance(tracer_from({}), NullTracer)
