"""The pytest form of the suite: subclass it as ``Test...`` and give it a ``hop_chain`` fixture."""

from typing import Any, ClassVar

import pytest

from amp_conformance.cases import CORE_CASES, Case
from amp_conformance.chain import HopChain
from amp_conformance.check import Exchange, check_case, normalize_exchange


class ConformanceSuite:
    """Runs every case in ``cases`` through the class's ``hop_chain`` fixture.

    A hop's tests subclass it, define ``hop_chain`` (returning a :class:`HopChain`), and
    may extend ``cases`` with hop-specific cases, override ``normalize`` for what the hop
    may legitimately change, or add test methods of their own::

        class TestKeyProxy(ConformanceSuite):
            cases = CORE_CASES + (my_extra_case,)

            @pytest.fixture(scope="class")
            @classmethod
            def hop_chain(cls) -> Iterator[HopChain]:
                with mock_upstream() as upstream, start_key_proxy(upstream) as entry:
                    yield HopChain(name="key proxy", entry_url=entry, upstream_url=upstream)
    """

    cases: ClassVar[tuple[Case, ...]] = CORE_CASES

    def pytest_generate_tests(self, metafunc: pytest.Metafunc) -> None:
        if "case" in metafunc.fixturenames:
            metafunc.parametrize("case", self.cases, ids=[case.name for case in self.cases])

    def normalize(self, exchange: Exchange) -> dict[str, Any]:
        return normalize_exchange(exchange)

    def test_the_chain_answers_like_its_upstream(self, hop_chain: HopChain, case: Case) -> None:
        check_case(hop_chain, case, normalize=self.normalize)
