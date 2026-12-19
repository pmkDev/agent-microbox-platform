"""``amp eval <dataset>``: run an eval and compare it with its committed baseline.

::

    amp eval pii [--corpus FILE] [--baseline FILE] [--models-dir DIR]
                 [--write-baseline [--tolerance T]]

``pii`` runs the PII service's detector, as deployed, over the labelled corpus and prints
recall and precision per entity type and language next to the baseline. It exits 0 when
every metric is at least its baseline minus the tolerance, 1 when one is below or the
baseline was measured on another corpus, and 2 when it cannot run (no baseline, no
models). ``--write-baseline`` measures and writes a new baseline instead of comparing:
commit it with the change that moved the numbers.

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
    return parser


def main(
    argv: Sequence[str],
    *,
    detector: Detector | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    args = _parser().parse_args(argv)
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


def entrypoint() -> None:
    sys.exit(main(sys.argv[1:]))
