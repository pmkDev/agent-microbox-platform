"""The CI evidence workflow's tooling (docs/ci-evidence.md, ticket #23): what a run of
scenario (d) costs from the key proxy's log, the watchdog that pulls the kill switch
before the run's ceiling, the leak check before anything is uploaded, the summary and
the recording's pages, and the optional Langfuse trace."""

import base64
import io
import json
import sys
from pathlib import Path

import httpx2
import pytest
from amp_eval.cost import PRICING
from amp_eval.evidence import (
    Budget,
    find_leaks,
    langfuse_batch,
    main,
    send_to_langfuse,
    summarize,
)

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"


def _line(
    model: str | None = HAIKU,
    *,
    input_tokens: int = 1000,
    output_tokens: int = 100,
    cache_creation: int | None = None,
    cache_read: int | None = None,
    status: int = 200,
    path: str = "/v1/messages",
) -> str:
    return json.dumps(
        {
            "event": "request",
            "method": "POST",
            "path": path,
            "status": status,
            "latency_ms": 900,
            "upstream": "anthropic",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_creation,
            "cache_read_input_tokens": cache_read,
            "model": model,
        }
    )


# --- What a call costs -------------------------------------------------------------------


def test_a_call_costs_its_tokens_at_its_model_s_price() -> None:
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.0)

    budget.add(_line(HAIKU, input_tokens=10_000, output_tokens=2_000))

    # Haiku 5.5: $0.10 per million input tokens, $0.50 per million output tokens.
    assert budget.spent_usd == pytest.approx(10_000 * 0.10 / 1e6 + 2_000 * 0.50 / 1e6)
    assert budget.calls == 1


def test_cache_writes_and_reads_are_billed_too() -> None:
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.0)

    budget.add(_line(HAIKU, input_tokens=0, output_tokens=0, cache_creation=10_000))
    budget.add(_line(HAIKU, input_tokens=0, output_tokens=0, cache_read=10_000))

    # A cache write at the one-hour write price (twice the input price), a read at a tenth.
    write, read = 10_000 * 0.10 * 2 / 1e6, 10_000 * 0.10 * 0.1 / 1e6
    assert budget.spent_usd == pytest.approx(write + read)


def test_long_prompts_cost_the_long_context_price_counting_the_cache() -> None:
    budget = Budget(ceiling_usd=10.0, reserve_usd=0.0)

    budget.add(_line(HAIKU, input_tokens=1_000, output_tokens=0, cache_read=150_000))

    # Above 100K input tokens, cache included: $0.50 per million input tokens.
    assert budget.spent_usd == pytest.approx((1_000 * 0.50 + 150_000 * 0.50 * 0.1) / 1e6)


def test_a_call_without_a_model_is_priced_as_the_dearest_known_model() -> None:
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.0)

    budget.add(_line(None, input_tokens=1_000, output_tokens=100))

    assert budget.spent_usd == pytest.approx(PRICING[SONNET].cost(1_000, 100))
    assert budget.state()["calls_without_model"] == 1


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(_line(status=429), id="refused-upstream"),
        pytest.param(_line(path="/v1/messages/count_tokens"), id="count-tokens"),
        pytest.param(json.dumps({"event": "listening", "addr": "0.0.0.0:8080"}), id="other-event"),
        pytest.param("not json", id="not-json"),
        pytest.param(json.dumps(["request"]), id="not-an-object"),
    ],
)
def test_only_answered_messages_calls_cost_something(line: str) -> None:
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.0)

    budget.add(line)

    assert budget.spent_usd == 0
    assert budget.calls == 0


# --- When the watchdog stops the run ---------------------------------------------------


def test_the_run_stops_before_the_next_calls_could_pass_the_ceiling() -> None:
    budget = Budget(ceiling_usd=0.01, reserve_usd=0.004)
    expensive = _line(HAIKU, input_tokens=30_000, output_tokens=0)  # $0.003 each

    budget.add(expensive)
    assert budget.stop_reason is None
    budget.add(expensive)  # $0.006 spent: $0.006 + $0.004 in flight reach the ceiling

    assert budget.stop_reason == "ceiling"
    assert budget.state()["stopped"] == "ceiling"


def test_a_model_without_a_price_stops_the_run_at_once() -> None:
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.0)

    budget.add(_line("claude-opus-9", input_tokens=1, output_tokens=1))

    assert budget.stop_reason == "unpriced model claude-opus-9"


def test_the_watchdog_pulls_the_kill_switch_once_and_keeps_counting(tmp_path: Path) -> None:
    state, tripped = tmp_path / "budget.json", tmp_path / "tripped"
    expensive = _line(HAIKU, input_tokens=60_000, output_tokens=0)  # $0.006 each
    stdin = io.StringIO("\n".join([expensive, expensive, expensive]) + "\n")
    trip = [sys.executable, "-c", f"open({str(tripped)!r}, 'a').write('x')"]

    code = main(
        [
            *("budget", "--ceiling-usd", "0.01", "--reserve-usd", "0.002"),
            *("--state", str(state), "--", *trip),
        ],
        stdin=stdin,
    )

    assert code == 0
    assert tripped.read_text() == "x", "the kill switch is pulled exactly once"
    written = json.loads(state.read_text())
    assert written["stopped"] == "ceiling"
    assert written["trip_exit_code"] == 0
    assert written["calls"] == 3, "calls already in flight still count"
    assert written["spent_usd"] == pytest.approx(0.018)


def test_the_watchdog_says_so_when_the_kill_switch_cannot_be_pulled(tmp_path: Path) -> None:
    state = tmp_path / "budget.json"
    stdin = io.StringIO(_line("claude-opus-9") + "\n")

    code = main(
        ["budget", "--state", str(state), "--", sys.executable, "-c", "raise SystemExit(4)"],
        stdin=stdin,
    )

    assert code == 1
    assert json.loads(state.read_text())["trip_exit_code"] == 4


def test_the_watchdog_writes_its_state_before_any_call(tmp_path: Path) -> None:
    state = tmp_path / "budget.json"

    assert main(["budget", "--state", str(state), "--", "true"], stdin=io.StringIO("")) == 0
    written = json.loads(state.read_text())
    assert (written["calls"], written["spent_usd"], written["stopped"]) == (0, 0, None)
    assert (written["ceiling_usd"], written["reserve_usd"]) == (1.0, 0.25)


# --- Nothing that looks like a key leaves the runner -----------------------------------


def test_a_key_shaped_value_anywhere_in_the_artefacts_is_a_leak(tmp_path: Path) -> None:
    (tmp_path / "clean.txt").write_text("dummy-secret-0000 is the dummy\n")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "log.jsonl").write_text('{"x": "sk-ant-oat01-canary0000"}\n')
    (tmp_path / "picture.gif").write_bytes(b"GIF89a\x00sk-ant-api03-canary0001\xff")

    leaks = find_leaks(tmp_path)

    assert sorted(leak.path for leak in leaks) == ["nested/log.jsonl", "picture.gif"]
    assert all("canary" not in str(leak) for leak in leaks), "a leak is never printed"


def test_the_current_credential_s_value_is_a_leak_whatever_its_shape(tmp_path: Path) -> None:
    secret = tmp_path / "credential"
    secret.write_text("opaque-token-value-without-a-known-shape\n")
    artefacts = tmp_path / "artefacts"
    artefacts.mkdir()
    (artefacts / "summary.md").write_text("token: opaque-token-value-without-a-known-shape")

    leaks = find_leaks(artefacts, secret_files=[secret])

    assert [(leak.path, leak.kind) for leak in leaks] == [("summary.md", "the credential")]


def test_the_leak_check_fails_without_printing_the_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "log.txt").write_text("sk-ant-oat01-canary0000")

    assert main(["leak-check", str(tmp_path)]) == 1
    assert main(["leak-check", str(tmp_path / "missing")]) == 2
    printed = capsys.readouterr()
    assert "log.txt" in printed.out + printed.err
    assert "canary" not in printed.out + printed.err


def test_clean_artefacts_pass_the_leak_check(tmp_path: Path) -> None:
    (tmp_path / "events.jsonl").write_text('{"type": "run_finished"}\n')
    empty = tmp_path / "empty-credential"
    empty.write_text("")

    assert main(["leak-check", str(tmp_path), "--secret-file", str(empty)]) == 0


# --- The summary and the recording's pages ---------------------------------------------


def _outputs(tmp_path: Path, *, passed: bool = True) -> Path:
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    checks = [
        {"name": "the agent exited 0", "passed": True},
        {"name": "the patch adds slugify to text.py", "passed": passed},
    ]
    result = {
        "scenario": "coding-task",
        "agent": "claude-code",
        "passed": passed,
        "checks": checks,
        "status": "succeeded",
        "denials": [],
    }
    (outputs / "result.json").write_text(json.dumps(result))
    run = {"run_id": "20261220T120000Z-0123456789abcdef", "status": "succeeded", "exit_code": 0}
    (outputs / "run.json").write_text(json.dumps(run))
    events = [
        {"type": "run_started", "run_id": run["run_id"]},
        {"type": "egress_allowed", "destination": "host.microsandbox.internal:8443"},
        {"type": "egress_allowed", "destination": "host.microsandbox.internal:8443"},
        {"type": "run_finished", "denials": {"dns": 0, "tcp": 0}},
    ]
    (outputs / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    (outputs / "patch.diff").write_text(
        "diff --git a/text.py b/text.py\n--- a/text.py\n+++ b/text.py\n"
        "@@ -3,0 +4,3 @@\n+def slugify(text: str) -> str:\n+    return text\n+\n"
    )
    return outputs


def _budget_state(tmp_path: Path) -> Path:
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.25)
    budget.add(_line(HAIKU, input_tokens=2_000, output_tokens=300, cache_read=18_000))
    budget.add(_line(HAIKU, input_tokens=500, output_tokens=200))
    path = tmp_path / "budget.json"
    path.write_text(json.dumps(budget.state()))
    return path


def test_the_summary_says_what_ran_what_it_did_and_what_it_cost(tmp_path: Path) -> None:
    summary = summarize(
        outputs=_outputs(tmp_path),
        budget=_budget_state(tmp_path),
        upstream="claude",
        commit="0123456789abcdef0123456789abcdef01234567",
        workflow_run="https://github.com/pmkDev/agent-microbox-platform/actions/runs/1",
    )

    assert summary["passed"] is True
    assert summary["upstream"] == "claude"
    assert summary["agent"] == "claude-code"
    assert summary["run"]["run_id"] == "20261220T120000Z-0123456789abcdef"
    assert summary["events"]["by_type"] == {
        "egress_allowed": 2,
        "run_finished": 1,
        "run_started": 1,
    }
    assert summary["events"]["denials"] == []
    assert summary["patch"] == {"files": ["text.py"], "added_lines": 3}
    assert summary["model_calls"]["calls"] == 2
    assert summary["model_calls"]["stopped"] is None
    assert summary["model_calls"]["spent_usd"] > 0


def test_the_summary_and_pages_are_written_for_the_artefact_and_the_tape(tmp_path: Path) -> None:
    target = tmp_path / "evidence"
    outputs, budget = _outputs(tmp_path, passed=False), _budget_state(tmp_path)

    code = main(
        [
            *("summary", "--outputs", str(outputs), "--budget", str(budget)),
            *("--upstream", "mock", "--out", str(target), "--commit", "abc"),
            *("--workflow-run", "https://example.invalid"),
        ]
    )

    assert code == 0
    written = json.loads((target / "summary.json").read_text())
    assert written["passed"] is False
    markdown = (target / "summary.md").read_text()
    assert "mock model" in markdown
    assert "| the patch adds slugify to text.py | failed |" in markdown
    pages = sorted(path.name for path in (target / "view").iterdir())
    assert pages == ["1-run.txt", "2-events.txt", "3-patch.txt", "4-cost.txt"]
    assert "+def slugify(text: str) -> str:" in (target / "view" / "3-patch.txt").read_text()
    assert "FAILED" in (target / "view" / "1-run.txt").read_text()


def test_the_summary_of_a_run_without_outputs_still_says_what_happened(tmp_path: Path) -> None:
    empty = tmp_path / "outputs"
    empty.mkdir()

    summary = summarize(
        outputs=empty,
        budget=tmp_path / "missing.json",
        upstream="claude",
        commit="",
        workflow_run="",
    )

    assert summary["passed"] is False
    assert summary["run"] == {}
    assert summary["model_calls"]["calls"] == 0


# --- Langfuse Cloud, optional ----------------------------------------------------------


def test_the_langfuse_trace_holds_the_run_and_one_generation_per_model_call(
    tmp_path: Path,
) -> None:
    summary = summarize(
        outputs=_outputs(tmp_path),
        budget=_budget_state(tmp_path),
        upstream="claude",
        commit="abc",
        workflow_run="https://example.invalid/run",
    )
    calls = [json.loads(_line(HAIKU, input_tokens=2_000, output_tokens=300, cache_read=18_000))]

    patch = (tmp_path / "outputs" / "patch.diff").read_text()

    batch = langfuse_batch(summary, calls, prompt="Add slugify.", patch=patch)

    trace, generation = batch[0], batch[1]
    assert trace["type"] == "trace-create"
    assert trace["body"]["name"] == "ci-evidence coding-task"
    assert trace["body"]["input"] == "Add slugify."
    assert "+def slugify(text: str) -> str:" in trace["body"]["output"]
    assert trace["body"]["metadata"]["run_id"] == "20261220T120000Z-0123456789abcdef"
    assert generation["type"] == "generation-create"
    assert generation["body"]["traceId"] == trace["body"]["id"]
    assert generation["body"]["model"] == HAIKU
    assert generation["body"]["usageDetails"] == {
        "input": 2_000,
        "output": 300,
        "cache_read_input_tokens": 18_000,
        "cache_creation_input_tokens": 0,
    }


def test_without_langfuse_keys_nothing_is_sent() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("nothing may be sent without keys")

    client = httpx2.Client(transport=httpx2.MockTransport(refuse))

    assert send_to_langfuse([{"type": "trace-create"}], env={}, http=client) == "not configured"


def test_with_langfuse_keys_the_batch_goes_to_the_ingestion_api() -> None:
    seen: list[httpx2.Request] = []

    def accept(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(207, json={"successes": [{"id": "1", "status": 201}], "errors": []})

    client = httpx2.Client(transport=httpx2.MockTransport(accept))
    env = {"LANGFUSE_PUBLIC_KEY": "pk-lf-dummy-0000", "LANGFUSE_SECRET_KEY": "sk-lf-dummy-0000"}

    assert send_to_langfuse([{"type": "trace-create"}], env=env, http=client) == "sent"
    (request,) = seen
    assert str(request.url) == "https://cloud.langfuse.com/api/public/ingestion"
    expected = base64.b64encode(b"pk-lf-dummy-0000:sk-lf-dummy-0000").decode()
    assert request.headers["authorization"] == f"Basic {expected}"
    assert json.loads(request.content)["batch"] == [{"type": "trace-create"}]


def test_a_refused_batch_is_reported_not_raised() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"message": "Invalid credentials"})

    client = httpx2.Client(transport=httpx2.MockTransport(refuse))
    env = {
        "LANGFUSE_PUBLIC_KEY": "pk-lf-dummy-0000",
        "LANGFUSE_SECRET_KEY": "sk-lf-dummy-0000",
        "LANGFUSE_BASE_URL": "https://langfuse.example.invalid/",
    }

    assert send_to_langfuse([{"type": "trace-create"}], env=env, http=client) == "failed (401)"


def test_the_watchdog_follows_a_log_file_until_told_to_stop(tmp_path: Path) -> None:
    log, until, state = tmp_path / "key-proxy.log", tmp_path / "stop", tmp_path / "budget.json"
    log.write_text(_line(HAIKU) + "\n" + _line(HAIKU) + "\n")
    until.touch()

    code = main(
        ["budget", "--log", str(log), "--until", str(until), "--state", str(state), "--", "true"]
    )

    assert code == 0
    assert json.loads(state.read_text())["calls"] == 2


def test_the_end_of_the_key_proxy_s_log_stops_the_run(tmp_path: Path) -> None:
    # The log follower writes this line when its stream ends before the run did: a call
    # after it would go unseen, so the run stops (fail closed).
    budget = Budget(ceiling_usd=1.0, reserve_usd=0.0)

    budget.add(json.dumps({"event": "log_follow_ended"}))

    assert budget.stop_reason == "the key proxy's log ended"
