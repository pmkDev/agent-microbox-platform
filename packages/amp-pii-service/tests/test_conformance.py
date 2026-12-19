"""The hop conformance suite through PII service -> key proxy -> mock model.

The core cases carry no personal data, so the chain must answer exactly like the mock,
streaming cases included.
"""

from collections.abc import Iterator

import pytest
from amp_conformance import ConformanceSuite, HopChain, default_headers
from amp_pii_service.testing import ModelPath, ServePii, forwarder_headers


class TestPiiService(ConformanceSuite):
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


class TestPiiServiceBuffered(TestPiiService):
    """The same suite with streamed answers buffered and replayed."""

    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, model_path: ModelPath, serve_pii: ServePii) -> Iterator[HopChain]:
        with serve_pii(model_path.key_proxy_url, stream_mode="buffered") as entry:
            yield HopChain(
                name="PII service (buffered streams) -> key proxy -> mock",
                entry_url=entry,
                upstream_url=model_path.mock_url,
                entry_headers={**default_headers(), **forwarder_headers("run-conformance")},
            )
