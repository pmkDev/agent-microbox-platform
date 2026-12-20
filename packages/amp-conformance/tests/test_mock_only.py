"""The conformance suite for the chain "mock only": zero hops in front of the mock model."""

from collections.abc import Iterator

import pytest
from amp_conformance import ConformanceSuite, HopChain, mock_upstream


class TestMockOnly(ConformanceSuite):
    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls) -> Iterator[HopChain]:
        with mock_upstream() as url:
            yield HopChain(name="mock only", entry_url=url, upstream_url=url)
