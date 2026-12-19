"""The hop conformance suite through PII service -> key proxy -> mock model (non-streaming).

The core cases carry no personal data, so the chain must answer exactly like the mock.
Streaming cases wait for streaming re-identification; until then a streaming request is
refused with 501, which a named test below pins.
"""

from collections.abc import Iterator

import httpx
import pytest
from amp_conformance import CORE_CASES, ConformanceSuite, HopChain, ask, default_headers
from amp_pii_service.testing import ModelPath, ServePii, forwarder_headers

NON_STREAMING = tuple(case for case in CORE_CASES if not case.body.get("stream"))


def test_the_non_streaming_cases_are_most_of_the_suite() -> None:
    assert len(NON_STREAMING) == len(CORE_CASES) - 3


class TestPiiService(ConformanceSuite):
    cases = NON_STREAMING

    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, model_path: ModelPath, serve_pii: ServePii) -> Iterator[HopChain]:
        with serve_pii(model_path.key_proxy_url) as entry:
            yield HopChain(
                name="PII service -> key proxy -> mock",
                entry_url=entry,
                upstream_url=model_path.mock_url,
                entry_headers={**default_headers(), **forwarder_headers("run-conformance")},
            )

    def test_a_streaming_request_is_refused_until_streaming_is_supported(
        self, hop_chain: HopChain
    ) -> None:
        with httpx.Client(base_url=hop_chain.entry_url, headers=dict(hop_chain.entry_headers)) as c:
            response = c.post("/v1/messages", json=ask("Say hello.", stream=True))

        assert response.status_code == 501
        assert response.json()["error"]["type"] == "api_error"
        assert "stream" in response.json()["error"]["message"]
