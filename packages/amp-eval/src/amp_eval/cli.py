"""``amp eval <dataset>``: run an eval and compare it with its committed baseline.

::

    amp eval pii [--corpus FILE] [--baseline FILE] [--models-dir DIR]
                 [--write-baseline [--tolerance T]]
    amp eval rag [--dataset FILE] [--baseline FILE] [--models-dir DIR]
                 [--write-baseline [--tolerance T]] [--write-mock-fixtures]
    amp eval rag --real --upstream URL [--ceiling-usd USD] [--report-dir DIR]
                 [--dataset FILE] [--baseline FILE] [--models-dir DIR] [--write-baseline]

``pii`` runs the PII service's detector, as deployed, over the labelled corpus and prints
recall and precision per entity type and language next to the baseline. It exits 0 when
every metric is at least its baseline minus the tolerance, 1 when one is below or the
baseline was measured on another corpus, and 2 when it cannot run (no baseline, no
models). ``--write-baseline`` measures and writes a new baseline instead of comparing:
commit it with the change that moved the numbers.

``rag`` runs the RAG agent over the committed corpus through the real PII service, with
the mock model scripted from the dataset, and scores retrieval recall@k and MRR, citation
validity and refusal accuracy (:mod:`amp_eval.rag`). The exit codes are those of ``pii``;
the baseline also names the dataset it was measured on. ``--write-mock-fixtures`` writes
the dataset's replies into the mock model's packaged script, so the deployed mock answers
the eval questions too.

``rag --real`` is the real-model eval (:mod:`amp_eval.real`): the agent's and the judge's
calls go through the PII service to ``--upstream`` (in CI the key proxy in front of
Anthropic), under a hard cost ceiling (``--ceiling-usd``, default 1). It compares with
the real-model baseline (``baselines/rag-real.json``) and exits 0 when every metric holds
(or the baseline is not measured yet), 1 below it or on a baseline measured on something
else, 2 when it cannot run, and 3 when it stopped at the cost ceiling. ``--report-dir``
receives ``report.json``, ``report.txt``, ``summary.md`` and ``baseline-candidate.json``.
A complete run is recorded as a Langfuse dataset run when Langfuse keys are set
(:mod:`amp_eval.dataset_runs`).

The spaCy models are not downloaded here: ``amp-pii-models install`` puts them into
``--models-dir`` (default ``AMP_SPACY_MODELS_DIR`` or the user's cache).
"""

import argparse
import hashlib
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import TextIO

from amp_corpus import corpus_file, loads
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.models import default_models_dir, pinned_models
from amp_rag_agent.agent import DEFAULT_K

from amp_eval import rag, real
from amp_eval.cost import PRICING, CostMeter, Price
from amp_eval.dataset_runs import dataset_runs_from_env
from amp_eval.judge import JUDGE_MODEL
from amp_eval.pii import Baseline, BaselineError, compare, evaluate, measured, report

EXIT_BELOW_BASELINE = 1
EXIT_CANNOT_RUN = 2
EXIT_COST_CEILING = 3
DEFAULT_TOLERANCE = 0.01


def default_baseline() -> Path:
    """The committed PII baseline, ``baselines/pii.json`` in this package."""
    return Path(str(resources.files("amp_eval").joinpath("baselines", "pii.json")))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amp eval", description="Run an eval and compare it with its committed baseline."
    )
    datasets = parser.add_subparsers(dest="dataset", required=True)
    pii = datasets.add_parser("pii", help="the PII detector over the labelled corpus")
    pii.add_argument("--corpus", type=Path, default=None, help="corpus JSON lines")
    pii.add_argument("--baseline", type=Path, default=None, help="baseline JSON")
    pii.add_argument("--models-dir", type=Path, default=None, help="installed spaCy models")
    pii.add_argument(
        "--write-baseline", action="store_true", help="write the measured metrics as baseline"
    )
    pii.add_argument(
        "--tolerance",
        type=float,
        default=None,
        help=f"with --write-baseline: allowed drop per metric (default: kept, or "
        f"{DEFAULT_TOLERANCE})",
    )
    evaluate_rag = datasets.add_parser("rag", help="the RAG agent over the corpus, on the mock")
    evaluate_rag.add_argument(
        "--dataset", dest="dataset_file", type=Path, default=None, help="dataset JSON"
    )
    evaluate_rag.add_argument("--baseline", type=Path, default=None, help="baseline JSON")
    evaluate_rag.add_argument(
        "--models-dir", type=Path, default=None, help="installed spaCy models"
    )
    evaluate_rag.add_argument(
        "--write-baseline", action="store_true", help="write the measured metrics as baseline"
    )
    evaluate_rag.add_argument(
        "--tolerance", type=float, default=None, help="with --write-baseline: allowed drop"
    )
    evaluate_rag.add_argument(
        "--write-mock-fixtures",
        action="store_true",
        help="write the dataset's replies into the mock model's packaged script",
    )
    evaluate_rag.add_argument(
        "--real", action="store_true", help="the real-model eval, judged by an LLM judge"
    )
    evaluate_rag.add_argument(
        "--upstream", default=None, help="with --real: the Messages API behind the PII service"
    )
    evaluate_rag.add_argument(
        "--ceiling-usd",
        type=float,
        default=real.DEFAULT_CEILING_USD,
        help=f"with --real: hard cost ceiling per run (default {real.DEFAULT_CEILING_USD})",
    )
    evaluate_rag.add_argument(
        "--report-dir", type=Path, default=None, help="with --real: where the report goes"
    )
    return parser


def main(
    argv: Sequence[str],
    *,
    detector: Detector | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    pricing: Mapping[str, Price] = PRICING,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    dataset_runs: real.DatasetRuns | None = None,
) -> int:
    args = _parser().parse_args(argv)
    if args.dataset == "rag" and args.real:
        runs = dataset_runs if dataset_runs is not None else dataset_runs_from_env(os.environ, err)
        return _rag_real(args, detector, out, err, pricing, clock, runs)
    if args.dataset == "rag":
        return _rag(args, detector, out, err)
    corpus_bytes = (
        corpus_file().read_bytes() if args.corpus is None else Path(args.corpus).read_bytes()
    )
    corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()
    baseline_path: Path = args.baseline if args.baseline is not None else default_baseline()
    baseline: Baseline | None = None
    if baseline_path.is_file():
        try:
            baseline = Baseline.from_json(baseline_path.read_text(encoding="utf-8"))
        except BaselineError as problem:
            print(f"amp eval: {baseline_path}: {problem}", file=err)
            return EXIT_CANNOT_RUN
    elif not args.write_baseline:
        print(
            f"amp eval: no baseline at {baseline_path}; measure one with --write-baseline",
            file=err,
        )
        return EXIT_CANNOT_RUN
    if detector is None:
        models_dir = args.models_dir if args.models_dir is not None else default_models_dir()
        try:
            detector = PresidioDetector(models_dir)
        except FileNotFoundError as problem:
            print(f"amp eval: {problem}; install them with: amp-pii-models install", file=err)
            return EXIT_CANNOT_RUN

    result = evaluate(detector, loads(corpus_bytes.decode("utf-8")))

    if args.write_baseline:
        tolerance = args.tolerance
        if tolerance is None:
            tolerance = DEFAULT_TOLERANCE if baseline is None else baseline.tolerance
        written = Baseline(
            corpus_sha256=corpus_sha256,
            tolerance=tolerance,
            models=tuple(pin.tag for pin in pinned_models()),
            metrics=measured(result),
        )
        baseline_path.write_text(written.to_json(), encoding="utf-8")
        print(report(result, written), file=out, end="")
        print(f"\nwrote the baseline to {baseline_path}", file=out)
        return 0

    if baseline is None:  # refused above, before the detector ran
        return EXIT_CANNOT_RUN
    print(report(result, baseline), file=out, end="")
    if baseline.corpus_sha256 != corpus_sha256:
        print(
            f"\nFAIL: the baseline was measured on another corpus "
            f"(sha256 {baseline.corpus_sha256[:12]}, this one {corpus_sha256[:12]}); "
            "measure it again with --write-baseline and commit it with the corpus change",
            file=out,
        )
        return EXIT_BELOW_BASELINE
    failures, improvements = compare(result, baseline)
    for improvement in improvements:
        print(f"\nabove baseline: {improvement}", file=out, end="")
    if failures:
        print(file=out)
        for failure in failures:
            print(f"FAIL: {failure}", file=out)
        return EXIT_BELOW_BASELINE
    print(f"\n\nPASS: every metric is within {baseline.tolerance} of the baseline", file=out)
    return 0


def _detector(models_dir: Path | None, err: TextIO) -> Detector | None:
    try:
        return PresidioDetector(models_dir if models_dir is not None else default_models_dir())
    except FileNotFoundError as problem:
        print(f"amp eval: {problem}; install them with: amp-pii-models install", file=err)
        return None


def _rag(args: argparse.Namespace, detector: Detector | None, out: TextIO, err: TextIO) -> int:
    dataset_path: Path = (
        args.dataset_file if args.dataset_file is not None else rag.default_dataset()
    )
    dataset_bytes = dataset_path.read_bytes()
    dataset = rag.load_dataset(dataset_path)
    if args.write_mock_fixtures:
        target = mock_rag_fixtures_file()
        target.write_text(rag.fixtures_json(dataset), encoding="utf-8")
        print(f"wrote the mock model's RAG fixtures to {target}", file=out)
        return 0
    corpus_bytes = corpus_file().read_bytes()
    baseline_path: Path = args.baseline if args.baseline is not None else rag.default_rag_baseline()
    baseline: rag.RagBaseline | None = None
    if baseline_path.is_file():
        try:
            baseline = rag.RagBaseline.from_json(baseline_path.read_text(encoding="utf-8"))
        except rag.RagBaselineError as problem:
            print(f"amp eval: {baseline_path}: {problem}", file=err)
            return EXIT_CANNOT_RUN
    elif not args.write_baseline:
        print(
            f"amp eval: no baseline at {baseline_path}; measure one with --write-baseline",
            file=err,
        )
        return EXIT_CANNOT_RUN
    if detector is None:
        detector = _detector(args.models_dir, err)
        if detector is None:
            return EXIT_CANNOT_RUN
    k = baseline.k if baseline is not None else DEFAULT_K
    result = rag.evaluate(dataset, loads(corpus_bytes.decode("utf-8")), detector, k=k)
    corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()

    if args.write_baseline:
        tolerance = args.tolerance
        if tolerance is None:
            tolerance = DEFAULT_TOLERANCE if baseline is None else baseline.tolerance
        written = rag.RagBaseline(
            corpus_sha256=corpus_sha256,
            dataset_sha256=dataset_sha256,
            k=k,
            tolerance=tolerance,
            metrics=result.metrics(),
        )
        baseline_path.write_text(written.to_json(), encoding="utf-8")
        print(rag.report(result, written), file=out, end="")
        print(f"\nwrote the baseline to {baseline_path}", file=out)
        return 0

    if baseline is None:  # refused above
        return EXIT_CANNOT_RUN
    print(rag.report(result, baseline), file=out, end="")
    for what, measured_on, now in (
        ("corpus", baseline.corpus_sha256, corpus_sha256),
        ("dataset", baseline.dataset_sha256, dataset_sha256),
    ):
        if measured_on != now:
            print(
                f"\nFAIL: the baseline was measured on another {what} "
                f"(sha256 {measured_on[:12]}, this one {now[:12]}); measure it again with "
                f"--write-baseline and commit it with the {what} change",
                file=out,
            )
            return EXIT_BELOW_BASELINE
    failures, improvements = rag.compare(result, baseline)
    for improvement in improvements:
        print(f"\nabove baseline: {improvement}", file=out, end="")
    if failures:
        print(file=out)
        for failure in failures:
            print(f"FAIL: {failure}", file=out)
        return EXIT_BELOW_BASELINE
    print(f"\n\nPASS: every metric is within {baseline.tolerance} of the baseline", file=out)
    return 0


def _rag_real(
    args: argparse.Namespace,
    detector: Detector | None,
    out: TextIO,
    err: TextIO,
    pricing: Mapping[str, Price],
    clock: Callable[[], datetime],
    dataset_runs: real.DatasetRuns,
) -> int:
    if not args.upstream:
        print("amp eval: --real needs --upstream URL (the key proxy in CI)", file=err)
        return EXIT_CANNOT_RUN
    missing = [m for m in (real.AGENT_MODEL, JUDGE_MODEL) if m not in pricing]
    if missing:
        print(f"amp eval: no price for {', '.join(missing)}: its cost cannot be bounded", file=err)
        return EXIT_CANNOT_RUN
    dataset_path: Path = (
        args.dataset_file if args.dataset_file is not None else rag.default_dataset()
    )
    dataset_bytes = dataset_path.read_bytes()
    dataset = rag.load_dataset(dataset_path)
    corpus_bytes = corpus_file().read_bytes()
    baseline_path: Path = (
        args.baseline if args.baseline is not None else real.default_real_baseline()
    )
    baseline: real.RealBaseline | None = None
    if baseline_path.is_file():
        try:
            baseline = real.RealBaseline.from_json(baseline_path.read_text(encoding="utf-8"))
        except real.RealBaselineError as problem:
            print(f"amp eval: {baseline_path}: {problem}", file=err)
            return EXIT_CANNOT_RUN
    elif not args.write_baseline:
        print(
            f"amp eval: no baseline at {baseline_path}; measure one with --write-baseline",
            file=err,
        )
        return EXIT_CANNOT_RUN
    if detector is None:
        detector = _detector(args.models_dir, err)
        if detector is None:
            return EXIT_CANNOT_RUN
    k = baseline.k if baseline is not None else DEFAULT_K
    meter = CostMeter(ceiling_usd=args.ceiling_usd, pricing=pricing)
    result = real.evaluate_real(
        dataset,
        loads(corpus_bytes.decode("utf-8")),
        detector,
        upstream_url=args.upstream,
        meter=meter,
        clock=clock,
        k=k,
    )
    measured_on = real.Measured(
        corpus_sha256=hashlib.sha256(corpus_bytes).hexdigest(),
        dataset_sha256=hashlib.sha256(dataset_bytes).hexdigest(),
    )
    complete = result.stopped is None
    candidate = real.candidate_baseline(result, measured_on, baseline) if complete else None
    comparison: real.Comparison | None = None
    if baseline is not None and not args.write_baseline:
        comparison = real.compare(result, baseline, measured_on)
    elif not complete:
        comparison = real.Comparison("cost_ceiling", (str(result.stopped),), ())
    shown = candidate if args.write_baseline else baseline
    document = real.report_document(result, shown, comparison)
    if args.report_dir is not None:
        real.write_report(args.report_dir, document, candidate)
    print(real.report_text(document), file=out, end="")
    if not complete:
        print(f"\nSTOPPED at the cost ceiling: {result.stopped}", file=out)
        return EXIT_COST_CEILING
    dataset_runs.record(real.dataset_run(document))
    if args.write_baseline and candidate is not None:
        baseline_path.write_text(candidate.to_json(), encoding="utf-8")
        print(f"\nwrote the baseline to {baseline_path}", file=out)
        return 0
    if comparison is None:  # pragma: no cover - a complete run with a baseline is compared
        return EXIT_CANNOT_RUN
    for improvement in comparison.improvements:
        print(f"\nabove baseline: {improvement}", file=out, end="")
    if comparison.verdict == "no_baseline":
        print(
            "\n\nPASS: the real-model baseline is not measured yet; commit the measured "
            "baseline-candidate.json as baselines/rag-real.json to start comparing",
            file=out,
        )
        return 0
    if comparison.failures:
        print(file=out)
        for failure in comparison.failures:
            print(f"FAIL: {failure}", file=out)
        return EXIT_BELOW_BASELINE
    print("\n\nPASS: every metric is within its tolerance of the baseline", file=out)
    return 0


def mock_rag_fixtures_file() -> Path:
    """The mock model's packaged RAG script, ``rag-fixtures.json`` in ``amp_mock_model``."""
    return Path(str(resources.files("amp_mock_model").joinpath("rag-fixtures.json")))


def entrypoint() -> None:
    sys.exit(main(sys.argv[1:]))
