"""Quality drift (ADR-0007): when the real-model eval opens the drift issue and posts to
Slack, the drill that proves that path on demand, and the key proxy's log scrubbed
before it is uploaded."""

import io
import json
from pathlib import Path

import pytest
from amp_eval.drift import DRILL_METRIC, decide, main, raised_baseline
from amp_eval.real import METRICS, RealBaseline, default_real_baseline
from amp_eval.scrub import scrub_lines


@pytest.mark.parametrize(
    ("event", "verdict", "drill", "alert"),
    [
        # The weekly run is the only one that alerts on its own.
        ("schedule", "below_baseline", False, True),
        ("schedule", "pass", False, False),
        ("schedule", "no_baseline", False, False),
        ("schedule", "baseline_mismatch", False, False),
        ("schedule", "cost_ceiling", False, False),
        ("schedule", "none", False, False),
        # A push to main, an approved pull request or a plain dispatch below the baseline
        # fails its job, no alert.
        ("push", "below_baseline", False, False),
        ("pull_request", "below_baseline", False, False),
        ("workflow_dispatch", "below_baseline", False, False),
        # The drill: a dispatch against the raised baseline alerts.
        ("workflow_dispatch", "below_baseline", True, True),
    ],
)
def test_who_alerts_on_quality_drift(event: str, verdict: str, drill: bool, alert: bool) -> None:
    decision = decide(event=event, verdict=verdict, drill=drill)

    assert decision.alert is alert
    assert decision.drill is drill
    assert decision.problem is None


@pytest.mark.parametrize("verdict", ["pass", "no_baseline", "baseline_mismatch", "none"])
def test_a_drill_that_does_not_end_below_its_raised_baseline_is_a_failure(verdict: str) -> None:
    decision = decide(event="workflow_dispatch", verdict=verdict, drill=True)

    assert decision.alert is False
    assert decision.problem is not None
    assert verdict in decision.problem


@pytest.mark.parametrize("event", ["schedule", "push", "pull_request"])
def test_a_drill_runs_only_on_dispatch(event: str) -> None:
    decision = decide(event=event, verdict="below_baseline", drill=True)

    assert decision.alert is False
    assert decision.problem is not None


def test_the_raised_baseline_is_out_of_reach_and_keeps_what_it_was_measured_on() -> None:
    committed = RealBaseline.from_json(default_real_baseline().read_text(encoding="utf-8"))

    raised = raised_baseline(committed)

    # Every metric is a fraction, at most 1: none can reach the raised baseline.
    assert DRILL_METRIC > 1
    assert raised.metrics == dict.fromkeys(METRICS, DRILL_METRIC)
    assert raised.tolerances == committed.tolerances
    assert (raised.corpus_sha256, raised.dataset_sha256, raised.judge_sha256) == (
        committed.corpus_sha256,
        committed.dataset_sha256,
        committed.judge_sha256,
    )
    assert (raised.agent_model, raised.judge_model) == (
        committed.agent_model,
        committed.judge_model,
    )


def test_the_command_writes_the_drill_baseline(tmp_path: Path) -> None:
    output = tmp_path / "drill-baseline.json"

    code = main(["drill-baseline", "--output", str(output)], out=io.StringIO(), err=io.StringIO())

    assert code == 0
    written = RealBaseline.from_json(output.read_text(encoding="utf-8"))
    assert written.metrics == dict.fromkeys(METRICS, DRILL_METRIC)


def test_the_command_prints_the_decision_as_step_outputs() -> None:
    out, err = io.StringIO(), io.StringIO()

    code = main(
        ["decide", "--event", "workflow_dispatch", "--verdict", "below_baseline", "--drill"],
        out=out,
        err=err,
    )

    assert code == 0, err.getvalue()
    assert out.getvalue().splitlines() == ["alert=true", "drill=true"]


def test_the_command_fails_a_drill_that_did_not_alert() -> None:
    out, err = io.StringIO(), io.StringIO()

    code = main(
        ["decide", "--event", "workflow_dispatch", "--verdict", "pass", "--drill"],
        out=out,
        err=err,
    )

    assert code == 1
    assert out.getvalue().splitlines() == ["alert=false", "drill=true"]
    assert err.getvalue().startswith("::error")


def test_the_key_proxy_log_is_scrubbed_with_the_redaction_rules() -> None:
    lines = [
        json.dumps(
            {"event": "request", "status": 200, "input_tokens": 12, "upstream": "anthropic"}
        ),
        json.dumps({"event": "odd", "authorization": "Bearer dummy-secret-0000"}),
        json.dumps({"event": "odd", "nested": {"x-api-key": "dummy-secret-0000"}}),
        "panicked at dummy-secret-0000",
        "",
    ]

    scrubbed = list(scrub_lines(lines))

    assert "dummy-secret-0000" not in "\n".join(scrubbed)
    assert json.loads(scrubbed[0])["input_tokens"] == 12
    assert json.loads(scrubbed[1])["authorization"] == "[REDACTED]"
    assert json.loads(scrubbed[2])["nested"]["x-api-key"] == "[REDACTED]"
    assert json.loads(scrubbed[3]) == {"event": "unparsed_line_dropped"}
    assert len(scrubbed) == 4
