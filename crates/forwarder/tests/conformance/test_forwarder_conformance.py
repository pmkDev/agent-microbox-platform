"""The hop conformance suite through forwarder -> PII service -> key proxy -> mock model.

The agent presents its own dummy key, which the forwarder drops; the PII service accepts
only the forwarder's service-account token; the mock accepts only the key proxy's
credential. So every passing case also proves that each hop replaced the credential.
"""

import json
import re
import ssl
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from amp_conformance import ConformanceSuite, HopChain, ask, default_headers
from amp_pii_service.pseudonyms import PATTERN
from amp_pii_service.testing import FORWARDER_TOKEN, ModelPath

from .conftest import RunningForwarder, ServePii, StartForwarder

AGENT_KEY = "caller-dummy-1111"
PLANTED = "Erika Mustermann"


def agent_headers() -> dict[str, str]:
    """What the agent in the box sends: its dummy key, and a run id of its own choosing."""
    return {
        **default_headers(),
        "x-api-key": AGENT_KEY,
        "authorization": f"Bearer {AGENT_KEY}",
        "x-run-id": "run-forged",
    }


def chain_through(forwarder: RunningForwarder, model_path: ModelPath, name: str) -> HopChain:
    return HopChain(
        name=name,
        entry_url=forwarder.url,
        upstream_url=model_path.mock_url,
        entry_headers=agent_headers(),
        entry_ca=forwarder.ca,
    )


class TestForwarder(ConformanceSuite):
    @pytest.fixture(scope="class")
    @classmethod
    def forwarder(
        cls, model_path: ModelPath, serve_pii: ServePii, start_forwarder: StartForwarder
    ) -> Iterator[RunningForwarder]:
        with (
            serve_pii(model_path.key_proxy_url) as pii,
            start_forwarder("run-conformance", pii) as forwarder,
        ):
            yield forwarder

    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, forwarder: RunningForwarder, model_path: ModelPath) -> HopChain:
        return chain_through(forwarder, model_path, "forwarder -> PII service -> key proxy -> mock")

    def test_the_logs_never_show_a_token_or_the_agents_key(
        self, hop_chain: HopChain, forwarder: RunningForwarder
    ) -> None:
        verify = ssl.create_default_context(cafile=str(forwarder.ca))
        with httpx.Client(
            base_url=hop_chain.entry_url, headers=dict(hop_chain.entry_headers), verify=verify
        ) as client:
            assert client.post("/v1/messages", json=ask("Say hello.")).status_code == 200
            assert (
                client.post("/v1/messages", json=ask("Say hello.", stream=True)).status_code == 200
            )

        lines = [json.loads(line) for line in forwarder.log.read_text().splitlines()]
        requests = [line for line in lines if line["event"] == "request"]
        assert len(requests) >= 2
        assert all(line["run_id"] == forwarder.run_id for line in requests)
        text = forwarder.log.read_text()
        assert FORWARDER_TOKEN not in text
        assert AGENT_KEY not in text


class TestForwarderBuffered(TestForwarder):
    """The same suite with the PII service buffering streamed answers."""

    @pytest.fixture(scope="class")
    @classmethod
    def forwarder(
        cls, model_path: ModelPath, serve_pii: ServePii, start_forwarder: StartForwarder
    ) -> Iterator[RunningForwarder]:
        with (
            serve_pii(model_path.key_proxy_url, stream_mode="buffered") as pii,
            start_forwarder("run-conformance-buffered", pii) as forwarder,
        ):
            yield forwarder


def pseudonym_sent_for(
    forwarder: RunningForwarder, model_path: ModelPath, text: str
) -> tuple[str, dict[str, Any]]:
    """Send ``text`` through ``forwarder``: the one pseudonym the mock saw, and the answer."""
    verify = ssl.create_default_context(cafile=str(forwarder.ca))
    with httpx.Client(base_url=forwarder.url, headers=agent_headers(), verify=verify) as client:
        response = client.post("/v1/messages", json=ask(text))
    assert response.status_code == 200, response.text
    received = json.dumps(model_path.received.bodies[-1])
    assert PLANTED not in received, "planted PII reached the model"
    pseudonyms = {match.group(0) for match in re.finditer(PATTERN, received)}
    assert len(pseudonyms) == 1, received
    return pseudonyms.pop(), response.json()


def test_the_pii_service_attributes_the_pseudonym_session_to_the_run_id(
    model_path: ModelPath,
    serve_pii: ServePii,
    start_forwarder: StartForwarder,
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    text = f"Please write to {PLANTED} about the invoice."
    with (
        serve_pii(model_path.key_proxy_url) as pii,
        start_forwarder("run-a", pii) as run_a,
        start_forwarder("run-b", pii) as run_b,
    ):
        first, _ = pseudonym_sent_for(run_a, model_path, text)
        again, _ = pseudonym_sent_for(run_a, model_path, text)
        other, answer = pseudonym_sent_for(run_b, model_path, text)

    assert first.startswith("[[PERSON_"), first
    assert again == first, "within one run the same value keeps its pseudonym"
    assert other != first, "two runs share a service-account token but not a pseudonym session"
    assert "[[" not in json.dumps(answer), "the answer is re-identified for the agent"
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    runs = [
        (line["caller_kind"], line["run_id"], line["status"])
        for line in logged
        if line.get("service") == "pii" and line.get("event") == "request"
    ]
    assert runs == [("forwarder", "run-a", 200)] * 2 + [("forwarder", "run-b", 200)]
