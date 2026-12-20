"""The real-model RAG eval (T3): the RAG agent on a real model, scored by an LLM judge.

``amp eval rag --real --upstream URL`` runs the RAG agent as deployed over the committed
corpus and dataset, on :data:`AGENT_MODEL`, with its calls going through the real PII
service (in this process, as in the mock eval) to ``URL``: in CI the key proxy, which
holds the short-lived federated Anthropic token and is the only part of the chain that
does. Each answer that is not a refusal is graded by the judge (:mod:`amp_eval.judge`)
on :data:`JUDGE_MODEL`, through the same PII service and key proxy.

Metrics: the mock eval's four (:mod:`amp_eval.rag`), now on the model's own judgement,
plus ``groundedness`` and ``answer_quality`` (the judge's 1..5 as 0..1, mean over the
judged answers). A refusal is not judged: refusal accuracy measures it.

Every call is metered (:mod:`amp_eval.cost`): the run stops before a call that could
pass the cost ceiling, keeps what it has, and says so (exit code 3).

The result goes to a report directory (``report.json``, ``report.txt``, ``summary.md``
and, for a complete run, ``baseline-candidate.json``), is compared with the committed
real-model baseline (``baselines/rag-real.json``, separate from the mock baseline) with a
tolerance per metric, and is recorded as a dataset run (:mod:`amp_eval.dataset_runs`).
"""

import asyncio
import io
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import anthropic
from amp_common.logs import JsonLogger
from amp_corpus import Posting
from amp_mock_model import serve as serve_asgi
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.auth import Caller, StaticVerifier
from amp_pii_service.detection import Detector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_rag_agent.agent import DEFAULT_K, Answer, RagAgent
from amp_rag_agent.model import ModelClient, ModelPathError, ModelReply, TokenSource
from amp_rag_agent.pii import PiiTraceClient
from amp_rag_agent.retrieval import Retriever
from amp_rag_agent.tracing import NullTracer
from anthropic.types import MessageParam, TextBlockParam, ToolParam

from amp_eval import rag
from amp_eval.cost import CostCeilingReached, CostMeter
from amp_eval.judge import (
    JUDGE_MODEL,
    NO_ANSWER_REFERENCE,
    Judge,
    Judged,
    Verdict,
    judge_content,
    judge_sha256,
)

AGENT_MODEL = "claude-haiku-5-5"
DEFAULT_CEILING_USD = 1.0
AGENT_MAX_TOKENS = 4096
#: Compared with the baseline. Retrieval does not depend on the model: tight tolerances.
METRICS = (
    "recall_at_k",
    "mrr",
    "citation_validity",
    "refusal_accuracy",
    "groundedness",
    "answer_quality",
)
DEFAULT_TOLERANCES: Mapping[str, float] = {
    "recall_at_k": 0.01,
    "mrr": 0.01,
    "citation_validity": 0.05,
    "refusal_accuracy": 0.05,
    "groundedness": 0.05,
    "answer_quality": 0.05,
}
_EVAL_TOKEN = "dummy-eval-token-0000"  # noqa: S105 - the agent's dummy identity
_EVAL_CALLER = Caller(principal="system:serviceaccount:amp:rag-agent", kind="rag-agent")
#: Retried model-path statuses: rate limited, overloaded, upstream trouble.
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 529})
_ATTEMPTS = 3
_MAX_BACKOFF_SECONDS = 30.0

Verdict_ = Literal["pass", "below_baseline", "baseline_mismatch", "no_baseline", "cost_ceiling"]
Sleep = Callable[[float], Awaitable[None]]


def default_real_baseline() -> Path:
    """The committed real-model baseline, ``baselines/rag-real.json`` in this package."""
    return Path(str(resources.files("amp_eval").joinpath("baselines", "rag-real.json")))


# --- metering the agent's model calls --------------------------------------------------


def _retry_after(value: str | None, attempt: int) -> float:
    try:
        seconds = float(value) if value is not None else 2.0**attempt
    except ValueError:
        seconds = 2.0**attempt
    return min(max(seconds, 0.0), _MAX_BACKOFF_SECONDS)


class MeteredModelClient(ModelClient):
    """The agent's model client, with every attempt reserved against the cost ceiling
    before it goes out and charged from its usage after."""

    def __init__(
        self, pii_service_url: str, *, token: TokenSource, meter: CostMeter, sleep: Sleep
    ) -> None:
        super().__init__(
            pii_service_url,
            token=token,
            model=AGENT_MODEL,
            max_tokens=AGENT_MAX_TOKENS,
            max_retries=0,
        )
        self._meter = meter
        self._sleep = sleep

    async def complete(
        self,
        *,
        system: Sequence[TextBlockParam],
        messages: Sequence[MessageParam],
        tools: Sequence[ToolParam],
        session: str,
        visitor: str | None = None,
    ) -> ModelReply:
        request = {"system": list(system), "messages": list(messages), "tools": list(tools)}
        for attempt in range(_ATTEMPTS):
            self._meter.reserve(self.model, request=request, max_tokens=AGENT_MAX_TOKENS)
            try:
                reply = await super().complete(
                    system=system, messages=messages, tools=tools, session=session, visitor=visitor
                )
            except ModelPathError as problem:
                if problem.status not in _RETRY_STATUSES or attempt == _ATTEMPTS - 1:
                    raise
                await self._sleep(_retry_after(problem.retry_after, attempt))
                continue
            self._meter.charge(self.model, reply.input_tokens, reply.output_tokens)
            return reply
        raise AssertionError("unreachable")  # pragma: no cover


async def _judge_with_retries(
    judge: Judge, content: list[TextBlockParam], session: str, sleep: Sleep
) -> Judged:
    for attempt in range(_ATTEMPTS):
        try:
            return await judge.judge(content, session=session)
        except anthropic.APIStatusError as problem:
            if problem.status_code not in _RETRY_STATUSES or attempt == _ATTEMPTS - 1:
                return Judged(None, "model_path_error")
            await sleep(_retry_after(problem.response.headers.get("retry-after"), attempt))
        except anthropic.APIError:
            return Judged(None, "model_path_error")
    raise AssertionError("unreachable")  # pragma: no cover


# --- the run -----------------------------------------------------------------------------


@dataclass(frozen=True)
class RealScored:
    """One question's outcome: the answer (or the error), the judge's verdict, the cost."""

    question: rag.Question
    answer: Answer | None
    error: str | None
    judged: Judged | None
    cost_usd: float

    @property
    def verdict(self) -> Verdict | None:
        return None if self.judged is None else self.judged.verdict

    @property
    def right(self) -> bool:
        return self.answer is not None and self.answer.refused == (not self.question.gold)


@dataclass(frozen=True)
class RealResult:
    k: int
    started_at: datetime
    finished_at: datetime
    scored: tuple[RealScored, ...]
    not_run: tuple[str, ...]
    stopped: CostCeilingReached | None
    meter: CostMeter

    def metrics(self) -> dict[str, float | None]:
        """The compared metrics (:data:`METRICS`)."""
        answered = [rag.Scored(s.question, s.answer) for s in self.scored if s.answer is not None]
        base = rag.RagResult(self.k, tuple(answered)).metrics()
        verdicts = [s.verdict for s in self.scored if s.verdict is not None]

        def mean(values: Sequence[float]) -> float | None:
            return round(sum(values) / len(values), 4) if values else None

        return {
            "recall_at_k": base["recall_at_k"],
            "mrr": base["mrr"],
            "citation_validity": base["citation_validity"],
            # An error is a wrong decision: the user got no answer either way.
            "refusal_accuracy": mean([1.0 if s.right else 0.0 for s in self.scored]),
            "groundedness": mean([Verdict.normalized(v.groundedness) for v in verdicts]),
            "answer_quality": mean([Verdict.normalized(v.answer_quality) for v in verdicts]),
        }

    def counts(self) -> dict[str, int]:
        return {
            "questions": len(self.scored),
            "judged": sum(1 for s in self.scored if s.verdict is not None),
            "judge_failures": sum(
                1 for s in self.scored if s.judged is not None and s.judged.verdict is None
            ),
            "errors": sum(1 for s in self.scored if s.error is not None),
            "not_run": len(self.not_run),
        }


async def _run(
    dataset: rag.RagDataset,
    retriever: Retriever,
    agent: RagAgent,
    judge: Judge,
    meter: CostMeter,
    sleep: Sleep,
) -> tuple[list[RealScored], CostCeilingReached | None]:
    scored: list[RealScored] = []
    stopped: CostCeilingReached | None = None
    try:
        for question in dataset.questions:
            session = f"eval-{question.id}"
            before = meter.spent_usd
            try:
                answer = await agent.ask(question.question, session=session)
            except CostCeilingReached as stop:
                stopped = stop
                break
            except ModelPathError as problem:
                error = f"{problem.status} {problem.kind}"
                scored.append(RealScored(question, None, error, None, meter.spent_usd - before))
                continue
            judged: Judged | None = None
            if not answer.refused:
                given: list[Posting] = []
                for hit in answer.retrieved:
                    posting = retriever.posting(hit.posting_id)
                    if posting is not None:
                        given.append(posting)
                reference = (
                    str(question.reply.get("answer", "")) if question.gold else NO_ANSWER_REFERENCE
                )
                content = judge_content(
                    question_id=question.id,
                    question=question.question,
                    reference=reference,
                    postings=given,
                    answer=answer,
                )
                try:
                    judged = await _judge_with_retries(judge, content, session, sleep)
                except CostCeilingReached as stop:
                    stopped = stop
            scored.append(RealScored(question, answer, None, judged, meter.spent_usd - before))
            if stopped is not None:
                break
    finally:
        await agent.aclose()
        await judge.aclose()
    return scored, stopped


def evaluate_real(
    dataset: rag.RagDataset,
    postings: Sequence[Posting],
    detector: Detector,
    *,
    upstream_url: str,
    meter: CostMeter,
    clock: Callable[[], datetime],
    k: int = DEFAULT_K,
    sleep: Sleep = asyncio.sleep,
) -> RealResult:
    """Every question through the agent and the judge, until done or the ceiling is near."""
    started = clock()
    pii = create_pii_app(
        upstream_url=upstream_url,
        detector=detector,
        store=InMemoryMappingStore(ttl_seconds=3600),
        verifier=StaticVerifier({_EVAL_TOKEN: _EVAL_CALLER}),
        logger=JsonLogger(io.StringIO(), service="pii"),
    )
    retriever = Retriever.over(postings)
    with serve_asgi(pii) as pii_url:
        token = lambda: _EVAL_TOKEN  # noqa: E731
        agent = RagAgent(
            retriever=retriever,
            model=MeteredModelClient(pii_url, token=token, meter=meter, sleep=sleep),
            pii=PiiTraceClient(pii_url, token=token),
            tracer=NullTracer(),
            k=k,
        )
        judge = Judge(pii_url, token=token, meter=meter)
        scored, stopped = asyncio.run(_run(dataset, retriever, agent, judge, meter, sleep))
    done = {s.question.id for s in scored}
    return RealResult(
        k=k,
        started_at=started,
        finished_at=clock(),
        scored=tuple(scored),
        not_run=tuple(q.id for q in dataset.questions if q.id not in done),
        stopped=stopped,
        meter=meter,
    )


# --- the baseline ------------------------------------------------------------------------


class RealBaselineError(ValueError):
    """A file that cannot be read as a real-model baseline."""


@dataclass(frozen=True)
class RealBaseline:
    """Real-model metrics measured once, with what they were measured on.

    A metric of ``None`` is not measured yet and is not compared.
    """

    corpus_sha256: str
    dataset_sha256: str
    judge_sha256: str
    k: int
    agent_model: str
    judge_model: str
    tolerances: dict[str, float]
    metrics: dict[str, float | None]

    @property
    def measured(self) -> bool:
        return any(value is not None for value in self.metrics.values())

    def to_json(self) -> str:
        document = {
            "dataset": "rag-real",
            "corpus_sha256": self.corpus_sha256,
            "dataset_sha256": self.dataset_sha256,
            "judge_sha256": self.judge_sha256,
            "k": self.k,
            "agent_model": self.agent_model,
            "judge_model": self.judge_model,
            "tolerances": self.tolerances,
            "metrics": self.metrics,
        }
        return json.dumps(document, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "RealBaseline":
        try:
            document = cast(dict[str, Any], json.loads(text))
            if document["dataset"] != "rag-real":
                raise RealBaselineError("not a real-model RAG baseline")
            tolerances = cast(dict[str, Any], document["tolerances"])
            metrics = cast(dict[str, Any], document["metrics"])
            parsed_tolerances = {name: float(tolerances[name]) for name in METRICS}
            for name, tolerance in parsed_tolerances.items():
                if not 0 <= tolerance < 1:
                    raise RealBaselineError(f"{name}: tolerance {tolerance} is not in [0, 1)")
            return cls(
                corpus_sha256=str(document["corpus_sha256"]),
                dataset_sha256=str(document["dataset_sha256"]),
                judge_sha256=str(document["judge_sha256"]),
                k=int(document["k"]),
                agent_model=str(document["agent_model"]),
                judge_model=str(document["judge_model"]),
                tolerances=parsed_tolerances,
                metrics={
                    name: None if metrics.get(name) is None else float(metrics[name])
                    for name in METRICS
                },
            )
        except (ValueError, KeyError, TypeError, AttributeError) as problem:
            if isinstance(problem, RealBaselineError):
                raise
            raise RealBaselineError(f"not a valid real-model baseline: {problem!r}") from problem


@dataclass(frozen=True)
class Measured:
    """What a run was measured on, to check against a baseline."""

    corpus_sha256: str
    dataset_sha256: str
    judge_sha256: str = field(default_factory=judge_sha256)


def candidate_baseline(
    result: RealResult, measured_on: Measured, previous: RealBaseline | None
) -> RealBaseline:
    """The run's metrics as a baseline, keeping the previous baseline's tolerances."""
    tolerances = dict(DEFAULT_TOLERANCES) if previous is None else dict(previous.tolerances)
    return RealBaseline(
        corpus_sha256=measured_on.corpus_sha256,
        dataset_sha256=measured_on.dataset_sha256,
        judge_sha256=measured_on.judge_sha256,
        k=result.k,
        agent_model=AGENT_MODEL,
        judge_model=JUDGE_MODEL,
        tolerances=tolerances,
        metrics=result.metrics(),
    )


@dataclass(frozen=True)
class Comparison:
    verdict: Verdict_
    failures: tuple[str, ...]
    improvements: tuple[str, ...]


def compare(result: RealResult, baseline: RealBaseline, measured_on: Measured) -> Comparison:
    """The run against the baseline: what fell below it and what rose above it."""
    if result.stopped is not None:
        return Comparison("cost_ceiling", (str(result.stopped),), ())
    mismatches = [
        f"the baseline was measured on another {what} (sha256 {then[:12]}, this one "
        f"{now[:12]}); measure it again with --write-baseline and commit it with the change"
        for what, then, now in (
            ("corpus", baseline.corpus_sha256, measured_on.corpus_sha256),
            ("dataset", baseline.dataset_sha256, measured_on.dataset_sha256),
            ("judge", baseline.judge_sha256, measured_on.judge_sha256),
        )
        if then != now
    ]
    if baseline.agent_model != AGENT_MODEL or baseline.judge_model != JUDGE_MODEL:
        mismatches.append(
            f"the baseline was measured with {baseline.agent_model} judged by "
            f"{baseline.judge_model}; this run uses {AGENT_MODEL} judged by {JUDGE_MODEL}"
        )
    if mismatches:
        return Comparison("baseline_mismatch", tuple(mismatches), ())
    if not baseline.measured:
        return Comparison("no_baseline", (), ())
    failures: list[str] = []
    improvements: list[str] = []
    for name, value in result.metrics().items():
        minimum = baseline.metrics.get(name)
        tolerance = baseline.tolerances[name]
        if minimum is None:
            continue
        if value is None:
            failures.append(f"{name} cannot be measured (baseline {minimum:.4f})")
        elif value < minimum - tolerance:
            failures.append(
                f"{name} {value:.4f} is below the baseline {minimum:.4f} minus {tolerance}"
            )
        elif value > minimum + tolerance:
            improvements.append(f"{name} {value:.4f} (baseline {minimum:.4f})")
    verdict: Verdict_ = "below_baseline" if failures else "pass"
    return Comparison(verdict, tuple(failures), tuple(improvements))


# --- reporting ---------------------------------------------------------------------------


def _score(verdict: Verdict | None, which: str) -> float | None:
    if verdict is None:
        return None
    return Verdict.normalized(verdict.groundedness if which == "g" else verdict.answer_quality)


def report_document(
    result: RealResult, baseline: RealBaseline | None, comparison: Comparison | None
) -> dict[str, Any]:
    """Everything about the run as JSON: per question, aggregates, cost, the verdict."""
    questions: list[dict[str, Any]] = []
    for s in result.scored:
        answer = s.answer
        ids = [] if answer is None else [h.posting_id for h in answer.retrieved]
        verdict = s.verdict
        questions.append(
            {
                "id": s.question.id,
                "kind": "answerable" if s.question.gold else "unanswerable",
                "language": s.question.language,
                "question": s.question.question,
                "gold": list(s.question.gold),
                "gold_ranks": sorted(ids.index(g) + 1 for g in s.question.gold if g in ids),
                "error": s.error,
                "refused": None if answer is None else answer.refused,
                "refusal_reason": None if answer is None else answer.refusal_reason,
                "answer": None if answer is None else answer.answer,
                "citations": []
                if answer is None
                else [{"posting_id": c.posting_id, "quote": c.quote} for c in answer.citations],
                "right": s.right,
                "groundedness": _score(verdict, "g"),
                "answer_quality": _score(verdict, "q"),
                "unsupported_claims": [] if verdict is None else list(verdict.unsupported_claims),
                "groundedness_reasoning": None
                if verdict is None
                else verdict.groundedness_reasoning,
                "answer_quality_reasoning": None
                if verdict is None
                else verdict.answer_quality_reasoning,
                "judge_error": None if s.judged is None else s.judged.failure,
                "cost_usd": round(s.cost_usd, 8),
            }
        )
    meter = result.meter
    return {
        "eval": "rag-real",
        "started_at": result.started_at.isoformat(),
        "finished_at": result.finished_at.isoformat(),
        "agent_model": AGENT_MODEL,
        "judge_model": JUDGE_MODEL,
        "k": result.k,
        "verdict": None if comparison is None else comparison.verdict,
        "failures": [] if comparison is None else list(comparison.failures),
        "improvements": [] if comparison is None else list(comparison.improvements),
        "metrics": {**result.metrics(), **result.counts()},
        "baseline": None
        if baseline is None
        else {"metrics": baseline.metrics, "tolerances": baseline.tolerances},
        "cost": {
            "ceiling_usd": meter.ceiling_usd,
            "total_usd": round(meter.spent_usd, 8),
            "by_model_usd": {m: round(v, 8) for m, v in meter.by_model_usd().items()},
            "stopped": None if result.stopped is None else str(result.stopped),
        },
        "not_run": list(result.not_run),
        "questions": questions,
    }


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


def report_text(document: Mapping[str, Any]) -> str:
    """The report for a terminal: one line per question, then metrics and cost."""
    lines = [
        f"Real-model RAG eval: {document['agent_model']} judged by {document['judge_model']}, "
        f"{len(document['questions'])} questions, k={document['k']}",
        "",
        f"{'question':<8} {'kind':<12} {'ranks':<8} {'outcome':<28} {'ground':>6} "
        f"{'qual':>6} {'cost $':>10}",
    ]
    for q in document["questions"]:
        if q["error"] is not None:
            outcome = f"error ({q['error']})"
        elif q["refused"]:
            outcome = f"refused ({q['refusal_reason']})"
        else:
            outcome = "answered: " + ",".join(c["posting_id"] for c in q["citations"])
        if q["judge_error"] is not None:
            outcome += f" [judge: {q['judge_error']}]"
        ranks = ",".join(str(r) for r in q["gold_ranks"]) or "-"
        mark = "" if q["right"] else " WRONG"
        lines.append(
            f"{q['id']:<8} {q['kind']:<12} {ranks:<8} {outcome + mark:<28} "
            f"{_cell(q['groundedness']):>6} {_cell(q['answer_quality']):>6} "
            f"{q['cost_usd']:>10.6f}"
        )
    for id_ in document["not_run"]:
        lines.append(f"{id_:<8} not run (cost ceiling)")
    lines += ["", f"{'metric':<18} {'value':>6} {'base':>6} {'tol':>5}"]
    baseline = cast(
        dict[str, dict[str, Any]], document["baseline"] or {"metrics": {}, "tolerances": {}}
    )
    for name in METRICS:
        tolerance = baseline["tolerances"].get(name)
        lines.append(
            f"{name:<18} {_cell(document['metrics'][name]):>6} "
            f"{_cell(baseline['metrics'].get(name)):>6} "
            f"{'-' if tolerance is None else f'{tolerance:.2f}':>5}"
        )
    m = document["metrics"]
    lines.append(
        f"judged {m['judged']}, judge failures {m['judge_failures']}, errors {m['errors']}, "
        f"not run {m['not_run']}"
    )
    cost = document["cost"]
    spent = ", ".join(f"{model} ${usd:.4f}" for model, usd in cost["by_model_usd"].items())
    lines.append(
        f"cost ${cost['total_usd']:.4f} of the ${cost['ceiling_usd']:.2f} ceiling"
        + (f" ({spent})" if spent else "")
    )
    return "\n".join(lines) + "\n"


def summary_markdown(document: Mapping[str, Any]) -> str:
    """A short summary for the job summary, the drift issue and Slack: numbers only."""
    verdicts = {
        "pass": "pass: every metric within its tolerance of the baseline",
        "below_baseline": "below the baseline: quality dropped beyond the tolerance",
        "baseline_mismatch": "baseline mismatch: measured on another corpus, dataset or judge",
        "no_baseline": "no real-model baseline measured yet",
        "cost_ceiling": "stopped at the cost ceiling",
    }
    baseline = cast(
        dict[str, dict[str, Any]], document["baseline"] or {"metrics": {}, "tolerances": {}}
    )
    failing = " ".join(document["failures"])
    lines = [
        f"**Real-model RAG eval** ({document['started_at']}): "
        f"{verdicts.get(str(document['verdict']), str(document['verdict']))}",
        "",
        "| Metric | Value | Baseline | Tolerance | |",
        "|---|---|---|---|---|",
    ]
    for name in METRICS:
        tolerance = baseline["tolerances"].get(name)
        status = "below" if f"{name} " in failing else ""
        lines.append(
            f"| {name} | {_cell(document['metrics'][name])} | "
            f"{_cell(baseline['metrics'].get(name))} | "
            f"{'-' if tolerance is None else tolerance} | {status} |"
        )
    cost = document["cost"]
    lines += [
        "",
        f"Agent {document['agent_model']}, judge {document['judge_model']}; "
        f"{document['metrics']['judged']} answers judged; cost ${cost['total_usd']:.4f} "
        f"of ${cost['ceiling_usd']:.2f}.",
    ]
    return "\n".join(lines) + "\n"


def write_report(directory: Path, document: Mapping[str, Any], candidate: RealBaseline | None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.json").write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (directory / "report.txt").write_text(report_text(document), encoding="utf-8")
    (directory / "summary.md").write_text(summary_markdown(document), encoding="utf-8")
    if candidate is not None:
        (directory / "baseline-candidate.json").write_text(candidate.to_json(), encoding="utf-8")


# --- dataset runs ------------------------------------------------------------------------


@dataclass(frozen=True)
class DatasetRunItem:
    """One question of a dataset run: ids, flags and scores; no answer text."""

    id: str
    input: dict[str, Any]
    expected_output: dict[str, Any]
    output: dict[str, Any]
    scores: dict[str, float]


@dataclass(frozen=True)
class DatasetRun:
    name: str
    metadata: dict[str, Any]
    items: tuple[DatasetRunItem, ...]


class DatasetRuns(Protocol):
    """Where a complete run is recorded (Langfuse, or nowhere)."""

    def record(self, run: DatasetRun) -> None: ...


def dataset_run(document: Mapping[str, Any]) -> DatasetRun:
    """The report as a dataset run."""
    items: list[DatasetRunItem] = []
    for q in document["questions"]:
        scores: dict[str, float] = {"refusal_right": 1.0 if q["right"] else 0.0}
        for name in ("groundedness", "answer_quality"):
            if q[name] is not None:
                scores[name] = float(q[name])
        items.append(
            DatasetRunItem(
                id=q["id"],
                input={"question": q["question"], "language": q["language"]},
                expected_output={"kind": q["kind"], "gold": q["gold"]},
                output={
                    "refused": q["refused"],
                    "refusal_reason": q["refusal_reason"],
                    "cited": [c["posting_id"] for c in q["citations"]],
                    "gold_ranks": q["gold_ranks"],
                    "judge_error": q["judge_error"],
                    "error": q["error"],
                },
                scores=scores,
            )
        )
    metrics = document["metrics"]
    return DatasetRun(
        name=f"rag-real {document['started_at']}",
        metadata={
            "agent_model": document["agent_model"],
            "judge_model": document["judge_model"],
            "verdict": document["verdict"],
            "cost_usd": document["cost"]["total_usd"],
            **{name: metrics[name] for name in METRICS},
        },
        items=tuple(items),
    )
