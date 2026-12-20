"""The cost meter: what a run has spent, from usage, and whether the next call may go out."""

import pytest
from amp_eval.cost import PRICING, CostCeilingReached, CostMeter, Price


def test_spend_is_priced_from_usage_per_million_tokens() -> None:
    meter = CostMeter(ceiling_usd=1.0, pricing={"m": Price(2.0, 10.0)})
    assert meter.charge("m", input_tokens=1_000_000, output_tokens=0) == pytest.approx(2.0)
    assert meter.charge("m", input_tokens=1_000, output_tokens=2_000) == pytest.approx(0.022)
    assert meter.spent_usd == pytest.approx(2.022)
    assert meter.by_model_usd() == {"m": pytest.approx(2.022)}


def test_a_long_prompt_is_priced_at_the_long_context_rate() -> None:
    # Claude Haiku 5.5: $0.10 / $0.50 up to 100K input tokens, $0.50 / $2.50 beyond.
    meter = CostMeter(ceiling_usd=1.0, pricing=PRICING)
    assert meter.charge("claude-haiku-5-5", 100_000, 1_000) == pytest.approx(0.0105)
    assert meter.charge("claude-haiku-5-5", 100_001, 1_000) == pytest.approx(0.0525005)


def test_the_committed_prices_are_the_published_ones() -> None:
    assert PRICING["claude-haiku-5-5"].input_usd_per_mtok == 0.10
    assert PRICING["claude-haiku-5-5"].output_usd_per_mtok == 0.50
    assert PRICING["claude-sonnet-5-5"].input_usd_per_mtok == 2.00
    assert PRICING["claude-sonnet-5-5"].output_usd_per_mtok == 10.00


def test_a_call_whose_worst_case_would_pass_the_ceiling_is_refused_before_it_goes_out() -> None:
    # 1000 bytes of request and max_tokens 1000 at $1 per token cannot fit into $1.
    meter = CostMeter(ceiling_usd=1.0, pricing={"m": Price(1e6, 1e6)})
    with pytest.raises(CostCeilingReached):
        meter.reserve("m", request={"messages": "x" * 1000}, max_tokens=1000)
    assert meter.spent_usd == 0


def test_a_call_that_fits_with_room_to_spare_may_go_out() -> None:
    meter = CostMeter(ceiling_usd=1.0, pricing={"m": Price(1.0, 1.0)})
    meter.reserve("m", request={"messages": "x" * 1000}, max_tokens=4096)


def test_what_was_spent_counts_against_the_next_call() -> None:
    meter = CostMeter(ceiling_usd=1.0, pricing={"m": Price(1.0, 1.0)})
    meter.charge("m", input_tokens=999_000, output_tokens=0)
    with pytest.raises(CostCeilingReached):
        meter.reserve("m", request={"messages": "x" * 1000}, max_tokens=4096)


def test_a_model_without_a_price_is_never_called() -> None:
    meter = CostMeter(ceiling_usd=1.0, pricing={})
    with pytest.raises(KeyError):
        meter.reserve("claude-unknown", request={}, max_tokens=1)
