"""The real-model suite through forwarder -> PII service -> key proxy -> a fake Ollama (T1).

The key proxy is configured as ./setup configures it for Ollama: no credential, and no
``count_tokens``. The fake Ollama (``amp_conformance.ollama_like``) has Ollama's quirks:
any credential or none, a plain-text 404 for every path but ``/v1/messages``, and a 404
for a model it does not have. So this proves the code paths of the Ollama upstream
without a GPU; the same suite against the real Ollama is the reference-machine test,
``test_ollama_reference.py``.
"""

import re
import ssl
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from amp_conformance import (
    HopChain,
    RealModelSuite,
    ask,
    ollama_like,
    real_model_cases,
    serve_asgi,
)
from amp_pii_service.testing import Recorder, key_proxy_in_front_of, recording

from .conftest import REPOSITORY, RunningForwarder, ServePii, StartForwarder
from .test_forwarder_conformance import AGENT_KEY, agent_headers

# Every request header that can carry a credential.
CREDENTIAL_HEADERS = ("authorization", "x-api-key", "proxy-authorization", "cookie")


def pinned_model(repository: Path = REPOSITORY) -> str:
    """The model tag ./setup pulls into Ollama (OLLAMA_MODEL in deploy/pins.env)."""
    pins = (repository / "deploy" / "pins.env").read_text()
    found = re.search(r'^OLLAMA_MODEL="([^"]+)"$', pins, re.MULTILINE)
    assert found is not None, "deploy/pins.env pins no OLLAMA_MODEL"
    return found.group(1)


MODEL = pinned_model()


@dataclass(frozen=True)
class OllamaPath:
    """The key proxy, configured for Ollama, in front of the recording fake Ollama."""

    key_proxy_url: str
    ollama_url: str
    received: Recorder


@pytest.fixture(scope="module")
def ollama_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[OllamaPath]:
    recorder = Recorder()
    with (
        serve_asgi(recording(ollama_like(MODEL), recorder)) as ollama_url,
        key_proxy_in_front_of(
            ollama_url,
            REPOSITORY,
            tmp_path_factory.mktemp("key-proxy-ollama"),
            name="ollama",
            count_tokens=False,
            credential=False,
        ) as key_proxy_url,
    ):
        yield OllamaPath(key_proxy_url=key_proxy_url, ollama_url=ollama_url, received=recorder)


@pytest.fixture(scope="module")
def forwarder(
    ollama_path: OllamaPath, serve_pii: ServePii, start_forwarder: StartForwarder
) -> Iterator[RunningForwarder]:
    with (
        serve_pii(ollama_path.key_proxy_url) as pii,
        start_forwarder("run-ollama", pii) as forwarder,
    ):
        yield forwarder


@pytest.fixture(scope="module")
def chain(forwarder: RunningForwarder, ollama_path: OllamaPath) -> HopChain:
    return HopChain(
        name="forwarder -> PII service -> key proxy -> fake Ollama",
        entry_url=forwarder.url,
        upstream_url=ollama_path.ollama_url,
        entry_headers=agent_headers(),
        # Ollama needs no credential; called directly, it gets none, so every credential
        # header it ever sees would have come through the chain.
        upstream_headers={"anthropic-version": "2023-06-01"},
        entry_ca=forwarder.ca,
    )


class TestOllamaChain(RealModelSuite):
    cases = real_model_cases(MODEL)

    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, chain: HopChain) -> HopChain:
        return chain


def through(chain: HopChain, path: str, body: dict[str, object]) -> httpx.Response:
    assert chain.entry_ca is not None
    verify = ssl.create_default_context(cafile=str(chain.entry_ca))
    with httpx.Client(
        base_url=chain.entry_url, headers=dict(chain.entry_headers), verify=verify
    ) as client:
        return client.post(path, json=body)


def test_no_credential_reaches_ollama(chain: HopChain, ollama_path: OllamaPath) -> None:
    assert through(chain, "/v1/messages", ask("Say hello.", model=MODEL)).status_code == 200

    assert ollama_path.received.headers, "nothing reached the fake Ollama"
    for headers in ollama_path.received.headers:
        for name in CREDENTIAL_HEADERS:
            assert name not in headers, f"{name} reached Ollama"
        assert "x-run-id" not in headers, "the run id is the PII service's, not Ollama's"
    assert AGENT_KEY not in ollama_path.received.text()


def test_count_tokens_is_refused_before_ollama(chain: HopChain, ollama_path: OllamaPath) -> None:
    before = len(ollama_path.received.bodies)
    body: dict[str, object] = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "How many tokens is this?"}],
    }

    for path in ("/v1/messages/count_tokens", "/v1/messages/count_tokens?beta=true"):
        answer = through(chain, path, body)

        assert answer.status_code == 404, answer.text
        assert answer.headers["content-type"].startswith("application/json")
        assert answer.json()["error"]["type"] == "not_found_error"
    assert len(ollama_path.received.bodies) == before, "count_tokens reached Ollama"


def test_a_model_ollama_does_not_have_comes_back_as_its_404(chain: HopChain) -> None:
    answer = through(chain, "/v1/messages", ask("Say hello.", model="claude-haiku-5-5"))

    assert answer.status_code == 404
    assert answer.json()["error"]["type"] == "not_found_error"
