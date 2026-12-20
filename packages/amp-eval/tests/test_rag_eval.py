"""``amp eval rag`` at its seam: a dataset in, metrics and a verdict out.

The eval runs the RAG agent over the committed corpus, through the real PII service, with
the mock model scripted from the dataset's replies. The small datasets here have metrics
worked out by hand; the committed dataset runs in CI (``amp eval rag``), which is the gate.
"""

import hashlib
import io
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from amp_corpus import corpus_file, load_postings
from amp_eval.cli import main
from amp_eval.rag import (
    RagBaseline,
    RagResult,
    default_dataset,
    default_rag_baseline,
    evaluate,
    load_dataset,
    mock_fixtures,
)
from amp_mock_model import default_fixtures
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.models import default_models_dir, install
from amp_rag_agent.pgvector import PgVectorStore
from amp_rag_agent.retrieval import HashingEmbedder
from amp_rag_agent.testing import pgvector_dsn


@pytest.fixture(scope="session")
def detector() -> Detector:
    models_dir = default_models_dir()
    install(models_dir)
    return PresidioDetector(models_dir)


@pytest.fixture(scope="session")
def pgvector() -> Iterator[str]:
    """The DSN of a Postgres with pgvector (see ``amp_rag_agent.testing.pgvector_dsn``)."""
    with pgvector_dsn() as dsn:
        yield dsn


def question(
    id_: str,
    text: str,
    gold: list[str],
    citations: list[tuple[str, str]],
    *,
    refused: bool = False,
    answer: str = "An answer.",
    language: str = "en",
) -> dict[str, Any]:
    return {
        "id": id_,
        "kind": "answerable" if gold else "unanswerable",
        "language": language,
        "question": text,
        "gold": gold,
        "reply": {
            "answer": answer,
            "citations": [{"posting_id": p, "quote": q} for p, q in citations],
            "refused": refused,
        },
    }


#: Worked example: recall@5 (1 + 1/2 + 1) / 3, MRR 1, citations 2 of 3 hold (the third
#: quote is not in its posting, so the agent refuses an answerable question), and 3 of 4
#: refusal decisions are right.
SMALL = [
    question("q1", "Welche Stelle hat die Kennziffer 2026-3245?", ["de-021"],
             [("de-021", "Kennziffer: 2026-3245")], language="de"),
    question("q2", "Which job has the reference 2026-7383?", ["en-021", "de-001"],
             [("en-021", "Ref: 2026-7383")]),
    question("q3", "What does the HGV Class 1 Driver job in Port Elsby pay?", ["en-013"],
             [("en-013", "£99k a year")]),
    question("q4", "What does an airline pilot earn in Brightwater?", [], [], refused=True),
]  # fmt: skip


def write_dataset(path: Path, questions: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps({"dataset": "rag", "questions": questions}), encoding="utf-8")
    return path


def amp_eval(*argv: str, detector: Detector | None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), detector=detector, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def small(tmp_path: Path) -> Path:
    return write_dataset(tmp_path / "rag.json", SMALL)


@pytest.fixture
def baseline(small: Path, tmp_path: Path, detector: Detector) -> Path:
    path = tmp_path / "baseline.json"
    code, out, err = amp_eval(
        "rag", "--dataset", str(small), "--baseline", str(path), "--write-baseline",
        detector=detector,
    )  # fmt: skip
    assert code == 0, out + err
    return path


def test_measures_retrieval_citations_and_refusals(baseline: Path) -> None:
    written = json.loads(baseline.read_text())

    assert written["metrics"] == {
        "recall_at_k": 0.8333,
        "mrr": 1.0,
        "citation_validity": 0.6667,
        "refusal_accuracy": 0.75,
    }
    assert written["k"] == 5
    assert written["tolerance"] == 0.01
    assert written["corpus_sha256"] == hashlib.sha256(corpus_file().read_bytes()).hexdigest()


def test_passes_on_its_baseline_and_reports_each_question(
    small: Path, baseline: Path, detector: Detector
) -> None:
    code, out, _ = amp_eval(
        "rag", "--dataset", str(small), "--baseline", str(baseline), detector=detector
    )

    assert code == 0, out
    assert "PASS" in out
    q3 = next(line for line in out.splitlines() if line.startswith("q3 "))
    assert "refused" in q3
    assert "no_valid_citation" in q3
    assert "WRONG" in q3


def test_fails_below_the_baseline_and_names_the_metric(
    small: Path, baseline: Path, detector: Detector
) -> None:
    raised = json.loads(baseline.read_text())
    raised["metrics"]["recall_at_k"] = 0.95
    baseline.write_text(json.dumps(raised))

    code, out, _ = amp_eval(
        "rag", "--dataset", str(small), "--baseline", str(baseline), detector=detector
    )

    assert code == 1
    assert "FAIL: recall_at_k 0.8333 is below the baseline 0.9500 minus 0.01" in out


def test_a_baseline_measured_on_another_dataset_fails(
    small: Path, baseline: Path, tmp_path: Path, detector: Detector
) -> None:
    changed = write_dataset(tmp_path / "changed.json", SMALL[:3])

    code, out, _ = amp_eval(
        "rag", "--dataset", str(changed), "--baseline", str(baseline), detector=detector
    )

    assert code == 1
    assert "measured on another dataset" in out


def test_without_a_baseline_it_cannot_run(small: Path, tmp_path: Path) -> None:
    code, _, err = amp_eval(
        "rag", "--dataset", str(small), "--baseline", str(tmp_path / "none.json"), detector=None
    )

    assert code == 2
    assert "--write-baseline" in err


def test_without_the_spacy_models_it_says_how_to_install_them(
    small: Path, baseline: Path, tmp_path: Path
) -> None:
    code, _, err = amp_eval(
        "rag", "--dataset", str(small), "--baseline", str(baseline),
        "--models-dir", str(tmp_path / "no-models"), detector=None,
    )  # fmt: skip

    assert code == 2
    assert "amp-pii-models install" in err


def test_a_dataset_whose_kind_contradicts_its_gold_is_rejected(tmp_path: Path) -> None:
    broken = write_dataset(
        tmp_path / "broken.json", [{**SMALL[0], "kind": "unanswerable"}]
    )  # answerable by its gold, unanswerable by its kind

    with pytest.raises(ValueError, match="q1"):
        load_dataset(broken)


def test_the_committed_dataset_has_answerable_and_unanswerable_questions() -> None:
    dataset = load_dataset(default_dataset())

    answerable = [q for q in dataset.questions if q.gold]
    unanswerable = [q for q in dataset.questions if not q.gold]
    assert 30 <= len(dataset.questions) <= 40
    assert len(answerable) >= 25
    assert len(unanswerable) >= 8
    assert {q.language for q in answerable} == {"de", "en"}
    assert any(len(q.gold) > 1 for q in answerable)


def test_the_committed_baseline_was_measured_on_the_committed_corpus_and_dataset() -> None:
    committed = RagBaseline.from_json(default_rag_baseline().read_text(encoding="utf-8"))

    assert committed.corpus_sha256 == hashlib.sha256(corpus_file().read_bytes()).hexdigest()
    assert committed.dataset_sha256 == hashlib.sha256(default_dataset().read_bytes()).hexdigest()


def test_the_mock_model_ships_the_replies_of_the_committed_dataset() -> None:
    # The deployed mock answers the eval questions the way the eval scripts it.
    packaged = {f.name: f for f in default_fixtures()}
    for fixture in mock_fixtures(load_dataset(default_dataset())):
        assert packaged.get(fixture.name) == fixture, (
            f"{fixture.name}: regenerate with amp eval rag --write-mock-fixtures"
        )


def test_the_committed_dataset_gives_the_same_result_on_pgvector(
    detector: Detector, pgvector: str
) -> None:
    dataset, postings = load_dataset(default_dataset()), load_postings()
    store = PgVectorStore.connect(
        pgvector, HashingEmbedder().dimensions, table=f"eval_{uuid.uuid4().hex}"
    )
    try:
        on_pgvector = evaluate(dataset, postings, detector, store=store)
    finally:
        store.close()
    in_memory = evaluate(dataset, postings, detector)

    def outcomes(result: RagResult) -> list[Any]:
        return [
            (
                s.question.id,
                [hit.posting_id for hit in s.answer.retrieved],
                s.answer.refused,
                [c.posting_id for c in s.answer.citations],
            )
            for s in result.scored
        ]

    assert outcomes(on_pgvector) == outcomes(in_memory)
    assert on_pgvector.metrics() == in_memory.metrics()
    committed = RagBaseline.from_json(default_rag_baseline().read_text(encoding="utf-8"))
    assert on_pgvector.metrics() == committed.metrics
