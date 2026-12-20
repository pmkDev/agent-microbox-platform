"""The RAG eval: the RAG agent over the corpus, on the mock model, scored per question.

Each question of the dataset is answerable (it names the gold postings that answer it)
or unanswerable (no posting does). It also holds the reply the mock model gives, the way
a model would: an answer with citations, or a refusal. The agent runs as deployed, with
its model calls going through the real PII service to the mock; the mock's script is
:func:`mock_fixtures` of the dataset.

Metrics (``k`` is the number of postings the agent retrieves):

- **recall_at_k**: over answerable questions, the share of gold postings in the top ``k``.
- **mrr**: over answerable questions, the mean reciprocal rank of the first gold posting
  in the top ``k`` (0 when none is there).
- **citation_validity**: over answerable questions, the citations that hold (the posting
  was given to the model and contains the quote) over the citations proposed.
- **refusal_accuracy**: over all questions, the share where the agent refused exactly
  when the question is unanswerable.

On the mock model, retrieval is measured as it is; citations and refusals measure the
agent's handling of what the model answers (a citation to a posting it was not given, an
invented quote, an answer without a citation), not the model's judgement. The real-model
eval measures that.
"""

import asyncio
import io
import json
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, cast

from amp_common.logs import JsonLogger
from amp_corpus import Posting
from amp_mock_model import Fixture
from amp_mock_model import create_app as create_mock_app
from amp_mock_model import serve as serve_asgi
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.auth import Caller, StaticVerifier
from amp_pii_service.detection import Detector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_rag_agent.agent import DEFAULT_K, Answer, RagAgent
from amp_rag_agent.answer import ANSWER_TOOL_NAME
from amp_rag_agent.retrieval import Retriever, VectorStore
from amp_rag_agent.tracing import NullTracer

METRICS = ("recall_at_k", "mrr", "citation_validity", "refusal_accuracy")
#: The RAG agent's identity towards the PII service in the eval; a dummy.
_EVAL_TOKEN = "dummy-eval-token-0000"  # noqa: S105
_EVAL_CALLER = Caller(principal="system:serviceaccount:amp:rag-agent", kind="rag-agent")
_MODEL = "claude-haiku-5-5"


def default_dataset() -> Path:
    """The committed RAG dataset, ``datasets/rag.json`` in this package."""
    return Path(str(resources.files("amp_eval").joinpath("datasets", "rag.json")))


def default_rag_baseline() -> Path:
    """The committed RAG baseline, ``baselines/rag.json`` in this package."""
    return Path(str(resources.files("amp_eval").joinpath("baselines", "rag.json")))


@dataclass(frozen=True)
class Question:
    id: str
    language: str
    question: str
    gold: tuple[str, ...]
    reply: dict[str, Any]
    note: str | None = None


@dataclass(frozen=True)
class RagDataset:
    questions: tuple[Question, ...]


def load_dataset(path: Path) -> RagDataset:
    """The dataset in ``path``. Raises ValueError for one that contradicts itself."""
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or cast(dict[str, Any], document).get("dataset") != "rag":
        raise ValueError(f"{path}: not a RAG dataset")
    questions: list[Question] = []
    seen: set[str] = set()
    for entry in cast(list[dict[str, Any]], cast(dict[str, Any], document)["questions"]):
        id_ = str(entry["id"])
        gold = tuple(str(g) for g in entry["gold"])
        kind = entry["kind"]
        if id_ in seen:
            raise ValueError(f"{id_}: the id is used twice")
        seen.add(id_)
        if kind not in ("answerable", "unanswerable") or (kind == "answerable") != bool(gold):
            raise ValueError(f"{id_}: kind {kind!r} does not match its gold postings {gold}")
        reply = cast(dict[str, Any], entry["reply"])
        if not {"answer", "citations", "refused"} <= set(reply):
            raise ValueError(f"{id_}: the reply needs answer, citations and refused")
        questions.append(
            Question(
                id=id_,
                language=str(entry["language"]),
                question=str(entry["question"]),
                gold=gold,
                reply=reply,
                note=entry.get("note"),
            )
        )
    return RagDataset(tuple(questions))


def mock_fixtures(dataset: RagDataset) -> list[Fixture]:
    """The mock model's script: each question gets its reply as a ``submit_answer`` call."""
    return [
        Fixture(
            name=question.id,
            when=question.question,
            content=[
                {
                    "type": "tool_use",
                    "id": f"toolu_mock_{question.id.replace('-', '_')}",
                    "name": ANSWER_TOOL_NAME,
                    "input": question.reply,
                }
            ],
        )
        for question in dataset.questions
    ]


def fixtures_json(dataset: RagDataset) -> str:
    """:func:`mock_fixtures` in the mock model's fixture file format."""
    entries = [
        {"name": f.name, "when": f.when, "content": f.content} for f in mock_fixtures(dataset)
    ]
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


@dataclass(frozen=True)
class Scored:
    """One question's outcome."""

    question: Question
    answer: Answer

    @property
    def ranks(self) -> list[int]:
        """The 1-based ranks of the gold postings among those retrieved."""
        ids = [hit.posting_id for hit in self.answer.retrieved]
        return sorted(ids.index(g) + 1 for g in self.question.gold if g in ids)

    @property
    def right(self) -> bool:
        return self.answer.refused == (not self.question.gold)


@dataclass(frozen=True)
class RagResult:
    k: int
    scored: tuple[Scored, ...]

    def metrics(self) -> dict[str, float | None]:
        answerable = [s for s in self.scored if s.question.gold]
        proposed = sum(s.answer.proposed_citations for s in answerable)
        rejected = sum(s.answer.rejected_citations for s in answerable)

        def mean(values: Sequence[float]) -> float | None:
            return round(sum(values) / len(values), 4) if values else None

        return {
            "recall_at_k": mean([len(s.ranks) / len(s.question.gold) for s in answerable]),
            "mrr": mean([1 / s.ranks[0] if s.ranks else 0.0 for s in answerable]),
            "citation_validity": round((proposed - rejected) / proposed, 4) if proposed else None,
            "refusal_accuracy": mean([1.0 if s.right else 0.0 for s in self.scored]),
        }


async def _ask_all(agent: RagAgent, dataset: RagDataset) -> list[Answer]:
    answers: list[Answer] = []
    for question in dataset.questions:
        answers.append(await agent.ask(question.question, session=f"eval-{question.id}"))
    await agent.aclose()
    return answers


def evaluate(
    dataset: RagDataset,
    postings: Sequence[Posting],
    detector: Detector,
    *,
    k: int = DEFAULT_K,
    store: VectorStore | None = None,
) -> RagResult:
    """Run every question through the RAG agent, the PII service and the scripted mock.

    The postings are ingested into ``store`` (in process memory by default; pgvector
    gives the same result, which a test holds).
    """
    mock = create_mock_app(mock_fixtures(dataset))
    with serve_asgi(mock) as mock_url:
        pii = create_pii_app(
            upstream_url=mock_url,
            detector=detector,
            store=InMemoryMappingStore(ttl_seconds=3600),
            verifier=StaticVerifier({_EVAL_TOKEN: _EVAL_CALLER}),
            logger=JsonLogger(io.StringIO(), service="pii"),  # its request logs are not the eval's
        )
        with serve_asgi(pii) as pii_url:
            agent = RagAgent.through_pii_service(
                pii_url,
                token=lambda: _EVAL_TOKEN,
                retriever=Retriever.over(postings, store=store),
                tracer=NullTracer(),
                model=_MODEL,
                k=k,
            )
            answers = asyncio.run(_ask_all(agent, dataset))
    return RagResult(
        k, tuple(Scored(q, a) for q, a in zip(dataset.questions, answers, strict=True))
    )


class RagBaselineError(ValueError):
    """A baseline file that cannot be read as one."""


@dataclass(frozen=True)
class RagBaseline:
    """The RAG metrics measured once, on one corpus and one dataset, minus ``tolerance``."""

    corpus_sha256: str
    dataset_sha256: str
    k: int
    tolerance: float
    metrics: dict[str, float | None]

    def to_json(self) -> str:
        document = {
            "dataset": "rag",
            "corpus_sha256": self.corpus_sha256,
            "dataset_sha256": self.dataset_sha256,
            "k": self.k,
            "tolerance": self.tolerance,
            "metrics": self.metrics,
        }
        return json.dumps(document, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "RagBaseline":
        try:
            document = json.loads(text)
            if document["dataset"] != "rag":
                raise RagBaselineError("not a RAG baseline")
            tolerance = float(document["tolerance"])
            if not 0 <= tolerance < 1:
                raise RagBaselineError(f"tolerance {tolerance} is not between 0 and 1")
            metrics = cast(dict[str, Any], document["metrics"])
            return cls(
                corpus_sha256=str(document["corpus_sha256"]),
                dataset_sha256=str(document["dataset_sha256"]),
                k=int(document["k"]),
                tolerance=tolerance,
                metrics={
                    name: None if metrics.get(name) is None else float(metrics[name])
                    for name in METRICS
                },
            )
        except (ValueError, KeyError, TypeError, AttributeError) as problem:
            raise RagBaselineError(f"not a valid RAG baseline: {problem!r}") from problem


def compare(result: RagResult, baseline: RagBaseline) -> tuple[list[str], list[str]]:
    """Metrics below the baseline minus its tolerance, and metrics above it plus tolerance."""
    failures: list[str] = []
    improvements: list[str] = []
    for name, value in result.metrics().items():
        minimum = baseline.metrics.get(name)
        if minimum is None:
            continue
        if value is None:
            failures.append(f"{name} cannot be measured (baseline {minimum:.4f})")
        elif value < minimum - baseline.tolerance:
            failures.append(
                f"{name} {value:.4f} is below the baseline {minimum:.4f} minus {baseline.tolerance}"
            )
        elif value > minimum + baseline.tolerance:
            improvements.append(f"{name} {value:.4f} (baseline {minimum:.4f})")
    return failures, improvements


def report(result: RagResult, baseline: RagBaseline | None = None) -> str:
    """One line per question, then the metrics next to the baseline's."""
    lines = [f"RAG eval over {len(result.scored)} questions, k={result.k}", ""]
    lines.append(f"{'question':<8} {'kind':<12} {'gold ranks':<12} {'outcome':<26} verdict")
    for scored in result.scored:
        kind = "answerable" if scored.question.gold else "unanswerable"
        ranks = ",".join(str(r) for r in scored.ranks) or "-"
        if scored.answer.refused:
            outcome = f"refused ({scored.answer.refusal_reason})"
        else:
            outcome = "answered: " + ",".join(c.posting_id for c in scored.answer.citations)
        verdict = "ok" if scored.right else "WRONG"
        lines.append(f"{scored.question.id:<8} {kind:<12} {ranks:<12} {outcome:<26} {verdict}")
    lines.append("")
    lines.append(f"{'metric':<18} {'value':>6} {'base':>6}")
    base = {} if baseline is None else baseline.metrics
    for name, value in result.metrics().items():
        lines.append(f"{name:<18} {_cell(value):>6} {_cell(base.get(name)):>6}")
    return "\n".join(lines) + "\n"


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"
