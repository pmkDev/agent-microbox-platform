"""``amp eval rag --real`` at its seam: the real-model eval, with the mock model standing in.

In CI (T3) the upstream is the key proxy in front of Anthropic; here it is the mock model,
which answers the RAG agent from the dataset's replies and the judge from a scripted
verdict per question. The pricing table and the clock are fakes, so every cost and time
in the report is known.
"""

import hashlib
import io
import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from amp_corpus import corpus_file
from amp_eval.cli import EXIT_BELOW_BASELINE, EXIT_COST_CEILING, main
from amp_eval.cost import Price
from amp_eval.drift import decide, raised_baseline
from amp_eval.judge import JUDGE_MODEL, judge_sha256
from amp_eval.rag import default_dataset, load_dataset, mock_fixtures
from amp_eval.real import AGENT_MODEL, DatasetRun, RealBaseline, default_real_baseline
from amp_mock_model import create_app, serve
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.models import default_models_dir, install

STARTED = datetime(2026, 12, 21, 3, 17, tzinfo=UTC)
#: $1 per million tokens in and $2 out for the agent's model, $3 and $4 for the judge's.
PRICING = {AGENT_MODEL: Price(1.0, 2.0), JUDGE_MODEL: Price(3.0, 4.0)}


@pytest.fixture(scope="session")
def detector() -> Detector:
    models_dir = default_models_dir()
    install(models_dir)
    return PresidioDetector(models_dir)


def question(
    id_: str,
    text: str,
    gold: list[str],
    citations: list[tuple[str, str]],
    *,
    refused: bool = False,
    answer: str = "An answer.",
) -> dict[str, Any]:
    return {
        "id": id_,
        "kind": "answerable" if gold else "unanswerable",
        "language": "en",
        "question": text,
        "gold": gold,
        "reply": {
            "answer": answer,
            "citations": [{"posting_id": p, "quote": q} for p, q in citations],
            "refused": refused,
        },
    }


#: q1 and q2 are answered and judged; q3's quote is not in its posting, so the agent
#: refuses an answerable question; q4 is refused rightly. Neither refusal is judged.
SMALL = [
    question("q1", "Which job has the reference 2026-3245?", ["de-021"],
             [("de-021", "Kennziffer: 2026-3245")], answer="The job with reference 2026-3245."),
    question("q2", "Which job has the reference 2026-7383?", ["en-021", "de-001"],
             [("en-021", "Ref: 2026-7383")], answer="The job with reference 2026-7383."),
    question("q3", "What does the HGV Class 1 Driver job in Port Elsby pay?", ["en-013"],
             [("en-013", "£99k a year")]),
    question("q4", "What does an airline pilot earn in Brightwater?", [], [], refused=True),
]  # fmt: skip


def verdict(groundedness: int, quality: int, unsupported: list[str] | None = None) -> str:
    return json.dumps(
        {
            "groundedness_reasoning": "Checked each claim against the postings.",
            "unsupported_claims": unsupported or [],
            "groundedness": groundedness,
            "answer_quality_reasoning": "Compared with the reference answer.",
            "answer_quality": quality,
        }
    )


@dataclass
class Upstream:
    """The mock model as the upstream, with what it received."""

    url: str
    received: list[dict[str, Any]] = field(default_factory=lambda: [])

    def judge_requests(self) -> list[dict[str, Any]]:
        return [body for body in self.received if body["model"] == JUDGE_MODEL]


@pytest.fixture
def small(tmp_path: Path) -> Path:
    path = tmp_path / "rag.json"
    path.write_text(json.dumps({"dataset": "rag", "questions": SMALL}), encoding="utf-8")
    return path


@contextmanager
def upstream_for(dataset: Path, verdicts: Mapping[str, str]) -> Generator[Upstream]:
    """The mock model scripted from ``dataset``, judging question ``id`` with ``verdicts``."""
    received: list[dict[str, Any]] = []

    def judge(body: dict[str, Any]) -> list[dict[str, Any]]:
        text = json.dumps(body["messages"][-1]["content"])
        for id_, reply in verdicts.items():
            if f"Question id: {id_}\\n" in text:
                return [{"type": "text", "text": reply}]
        return [{"type": "text", "text": "no verdict scripted"}]

    app = create_app(mock_fixtures(load_dataset(dataset)), reply=judge)

    async def recording(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        chunks: list[bytes] = []
        while True:
            message = await receive()
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        if scope["path"] == "/v1/messages":
            received.append(json.loads(body))

        async def replay() -> Any:
            return {"type": "http.request", "body": body, "more_body": False}

        await app(scope, replay, send)

    with serve(recording) as url:
        yield Upstream(url, received)


@dataclass
class FakeRuns:
    runs: list[DatasetRun] = field(default_factory=lambda: [])

    def record(self, run: DatasetRun) -> None:
        self.runs.append(run)


def amp_eval_real(
    *argv: str, detector: Detector, runs: FakeRuns | None = None
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["rag", "--real", *argv],
        detector=detector,
        out=out,
        err=err,
        pricing=PRICING,
        clock=lambda: STARTED,
        dataset_runs=runs if runs is not None else FakeRuns(),
    )
    return code, out.getvalue(), err.getvalue()


GOOD = {"q1": verdict(5, 4), "q2": verdict(5, 5, unsupported=["it is a remote job"])}


def test_scores_each_question_with_the_judge_and_reports_cost(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    baseline = tmp_path / "rag-real.json"
    reports = tmp_path / "report"
    with upstream_for(small, GOOD) as upstream:
        code, out, err = amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            "--report-dir", str(reports), "--write-baseline", detector=detector,
        )  # fmt: skip
        assert code == 0, err
        assert "wrote the baseline" in out

        report = json.loads((reports / "report.json").read_text(encoding="utf-8"))
        assert report["started_at"] == "2026-12-21T03:17:00+00:00"
        assert (report["agent_model"], report["judge_model"]) == (AGENT_MODEL, JUDGE_MODEL)
        per_question = {q["id"]: q for q in report["questions"]}
        # 1..5 on the rubric is 0..1 in the metrics. q2's judge gave groundedness 5 but named
        # an unsupported claim; the rubric caps that at 3.
        assert per_question["q1"]["groundedness"] == 1.0
        assert per_question["q1"]["answer_quality"] == 0.75
        assert per_question["q2"]["groundedness"] == 0.5
        assert per_question["q2"]["unsupported_claims"] == ["it is a remote job"]
        assert per_question["q3"]["groundedness"] is None  # refused: nothing to judge
        assert report["metrics"]["groundedness"] == 0.75
        assert report["metrics"]["answer_quality"] == 0.875
        assert report["metrics"]["refusal_accuracy"] == 0.75
        assert report["metrics"]["judged"] == 2

        # Every model call is paid for from its reported usage at the fake prices.
        cost = report["cost"]
        assert cost["ceiling_usd"] == 1.0
        assert cost["total_usd"] > 0
        assert cost["total_usd"] == pytest.approx(sum(cost["by_model_usd"].values()))
        assert cost["total_usd"] == pytest.approx(sum(q["cost_usd"] for q in report["questions"]))
        assert set(cost["by_model_usd"]) == {AGENT_MODEL, JUDGE_MODEL}

        # The judge asks the judge model for structured output, through the PII service.
        judged = upstream.judge_requests()
        assert len(judged) == 2
        assert all(b["output_config"]["format"]["type"] == "json_schema" for b in judged)
        assert all("@" not in json.dumps(b) for b in upstream.received)  # e-mails pseudonymized

    written = json.loads(baseline.read_text(encoding="utf-8"))
    assert written["dataset"] == "rag-real"
    assert written["metrics"]["groundedness"] == 0.75

    with upstream_for(small, GOOD) as upstream:
        code, out, _ = amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            detector=detector,
        )  # fmt: skip
        assert code == 0
        assert "q2" in out
        assert "PASS" in out


def test_a_quality_drop_beyond_the_tolerance_fails_and_names_the_metric(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    baseline = tmp_path / "rag-real.json"
    with upstream_for(small, GOOD) as upstream:
        amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            "--write-baseline", detector=detector,
        )  # fmt: skip
    reports = tmp_path / "report"
    worse = {"q1": verdict(2, 4), "q2": verdict(3, 5)}
    with upstream_for(small, worse) as upstream:
        code, out, _ = amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            "--report-dir", str(reports), detector=detector,
        )  # fmt: skip
    assert code == EXIT_BELOW_BASELINE
    assert "FAIL: groundedness 0.3750 is below the baseline 0.7500" in out
    report = json.loads((reports / "report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "below_baseline"
    summary = (reports / "summary.md").read_text(encoding="utf-8")
    assert "groundedness" in summary
    assert "below" in summary


def test_the_drill_baseline_turns_a_good_run_into_quality_drift(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    baseline = tmp_path / "rag-real.json"
    with upstream_for(small, GOOD) as upstream:
        amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            "--write-baseline", detector=detector,
        )  # fmt: skip
    drill = tmp_path / "drill-baseline.json"
    drill.write_text(
        raised_baseline(RealBaseline.from_json(baseline.read_text(encoding="utf-8"))).to_json(),
        encoding="utf-8",
    )
    reports = tmp_path / "report"
    with upstream_for(small, GOOD) as upstream:
        code, _, _ = amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(drill),
            "--report-dir", str(reports), detector=detector,
        )  # fmt: skip

    assert code == EXIT_BELOW_BASELINE
    verdict = json.loads((reports / "report.json").read_text(encoding="utf-8"))["verdict"]
    assert verdict == "below_baseline"
    assert decide(event="workflow_dispatch", verdict=verdict, drill=True).alert


def test_the_run_stops_before_a_call_could_exceed_the_cost_ceiling(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    baseline = tmp_path / "rag-real.json"
    reports = tmp_path / "report"
    # At $100,000 per million tokens a cent buys 100 tokens: enough for no call at all.
    expensive = {AGENT_MODEL: Price(1e5, 1e5), JUDGE_MODEL: Price(1e5, 1e5)}
    with upstream_for(small, GOOD) as upstream:
        out, err = io.StringIO(), io.StringIO()
        code = main(
            ["rag", "--real", "--upstream", upstream.url, "--dataset", str(small),
             "--baseline", str(baseline), "--report-dir", str(reports), "--ceiling-usd", "0.01",
             "--write-baseline"],
            detector=detector, out=out, err=err, pricing=expensive, clock=lambda: STARTED,
            dataset_runs=FakeRuns(),
        )  # fmt: skip
        assert code == EXIT_COST_CEILING
        assert upstream.received == []
    report = json.loads((reports / "report.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "cost_ceiling"
    assert report["cost"]["total_usd"] == 0
    assert "cost ceiling" in out.getvalue()
    assert not baseline.exists()  # an incomplete run is no baseline
    assert not (reports / "baseline-candidate.json").exists()


def test_a_ceiling_reached_midway_keeps_what_was_spent_below_it(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    reports = tmp_path / "report"
    # Five cents at these prices fit the worst case of an agent call (a few thousand
    # tokens at $1 and $2 per million), not that of a judge call ($3 and $4).
    ceiling = 0.05
    runs = FakeRuns()
    with upstream_for(small, GOOD) as upstream:
        out, err = io.StringIO(), io.StringIO()
        code = main(
            ["rag", "--real", "--upstream", upstream.url, "--dataset", str(small),
             "--baseline", str(tmp_path / "b.json"), "--report-dir", str(reports),
             "--ceiling-usd", str(ceiling), "--write-baseline"],
            detector=detector, out=out, err=err, pricing=PRICING, clock=lambda: STARTED,
            dataset_runs=runs,
        )  # fmt: skip
        assert code == EXIT_COST_CEILING
        assert [body["model"] for body in upstream.received] == [AGENT_MODEL]
    report = json.loads((reports / "report.json").read_text(encoding="utf-8"))
    assert 0 < report["cost"]["total_usd"] <= ceiling
    assert [q["id"] for q in report["questions"]] == ["q1"]
    assert report["questions"][0]["groundedness"] is None
    assert report["not_run"] == ["q2", "q3", "q4"]
    assert runs.runs == []  # an incomplete run is not recorded


def test_a_baseline_with_no_measurement_yet_passes_and_says_so(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    baseline = tmp_path / "rag-real.json"
    with upstream_for(small, GOOD) as upstream:
        amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            "--write-baseline", detector=detector,
        )  # fmt: skip
    document = json.loads(baseline.read_text(encoding="utf-8"))
    document["metrics"] = dict.fromkeys(document["metrics"])
    baseline.write_text(json.dumps(document), encoding="utf-8")
    reports = tmp_path / "report"
    with upstream_for(small, {"q1": verdict(1, 1), "q2": verdict(1, 1)}) as upstream:
        code, out, _ = amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small), "--baseline", str(baseline),
            "--report-dir", str(reports), detector=detector,
        )  # fmt: skip
    assert code == 0
    assert "not measured yet" in out
    candidate = json.loads((reports / "baseline-candidate.json").read_text(encoding="utf-8"))
    assert candidate["metrics"]["groundedness"] == 0.0


def test_a_verdict_that_is_not_the_schema_counts_as_a_judge_failure(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    reports = tmp_path / "report"
    with upstream_for(small, {"q1": verdict(5, 5), "q2": '{"groundedness": 9}'}) as upstream:
        amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small),
            "--baseline", str(tmp_path / "b.json"), "--report-dir", str(reports),
            "--write-baseline", detector=detector,
        )  # fmt: skip
    report = json.loads((reports / "report.json").read_text(encoding="utf-8"))
    per_question = {q["id"]: q for q in report["questions"]}
    assert per_question["q2"]["judge_error"] == "invalid_verdict"
    assert per_question["q2"]["groundedness"] is None
    assert report["metrics"]["judged"] == 1
    assert report["metrics"]["judge_failures"] == 1


def test_each_run_is_recorded_as_a_dataset_run(
    small: Path, tmp_path: Path, detector: Detector
) -> None:
    runs = FakeRuns()
    with upstream_for(small, GOOD) as upstream:
        amp_eval_real(
            "--upstream", upstream.url, "--dataset", str(small),
            "--baseline", str(tmp_path / "b.json"), "--write-baseline",
            detector=detector, runs=runs,
        )  # fmt: skip
    (run,) = runs.runs
    assert run.name == "rag-real 2026-12-21T03:17:00+00:00"
    assert [item.id for item in run.items] == ["q1", "q2", "q3", "q4"]
    q1 = run.items[0]
    assert q1.scores["groundedness"] == 1.0
    assert q1.scores["answer_quality"] == 0.75
    # The answer text stays in the report artefact; Langfuse gets ids, flags and scores.
    assert "answer" not in json.dumps(q1.output)
    assert run.metadata["agent_model"] == AGENT_MODEL


def test_without_an_upstream_the_real_eval_cannot_run(small: Path, detector: Detector) -> None:
    code, _, err = amp_eval_real("--dataset", str(small), detector=detector)
    assert code == 2
    assert "--upstream" in err


def test_the_committed_real_baseline_belongs_to_the_committed_corpus_dataset_and_judge() -> None:
    baseline = RealBaseline.from_json(default_real_baseline().read_text(encoding="utf-8"))
    corpus = hashlib.sha256(corpus_file().read_bytes()).hexdigest()
    dataset = hashlib.sha256(default_dataset().read_bytes()).hexdigest()
    assert (baseline.corpus_sha256, baseline.dataset_sha256) == (corpus, dataset)
    assert baseline.judge_sha256 == judge_sha256()
    assert (baseline.agent_model, baseline.judge_model) == (AGENT_MODEL, JUDGE_MODEL)
    assert baseline.k == 5
