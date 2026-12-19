"""``amp eval <dataset>``: run an eval and compare it with its committed baseline.

::

    amp eval pii [--corpus FILE] [--baseline FILE] [--models-dir DIR]
                 [--write-baseline [--tolerance T]]
    amp eval rag [--dataset FILE] [--baseline FILE] [--models-dir DIR]
                 [--write-baseline [--tolerance T]] [--write-mock-fixtures]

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

The spaCy models are not downloaded here: ``amp-pii-models install`` puts them into
``--models-dir`` (default ``AMP_SPACY_MODELS_DIR`` or the user's cache).
"""

import argparse
import hashlib
import sys
from collections.abc import Sequence
from importlib import resources
from pathlib import Path
from typing import TextIO

from amp_corpus import corpus_file, loads
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.models import default_models_dir, pinned_models
from amp_rag_agent.agent import DEFAULT_K

from amp_eval import rag
from amp_eval.pii import Baseline, BaselineError, compare, evaluate, measured, report

EXIT_BELOW_BASELINE = 1
EXIT_CANNOT_RUN = 2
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
    return parser


def main(
    argv: Sequence[str],
    *,
    detector: Detector | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    args = _parser().parse_args(argv)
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


def mock_rag_fixtures_file() -> Path:
    """The mock model's packaged RAG script, ``rag-fixtures.json`` in ``amp_mock_model``."""
    return Path(str(resources.files("amp_mock_model").joinpath("rag-fixtures.json")))


def entrypoint() -> None:
    sys.exit(main(sys.argv[1:]))
