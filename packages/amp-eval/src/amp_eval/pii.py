"""The PII eval: the detector over the labelled corpus, scored per entity type and language.

A label is **recalled** when findings of its entity type cover every character of it: a
finding that covers only "Lena" of "Lena Brandt" leaves the surname readable, so it does
not count. A finding is **correct** when it overlaps a label of its entity type. Recall is
recalled labels over labels, precision correct findings over findings; either is ``None``
where there is nothing to divide by. Each entity type is scored per corpus language and
over all languages (``all``).
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from amp_corpus import ENTITY_TYPES, LANGUAGES, PiiLabel, Posting
from amp_pii_service.detection import Detector, Finding

ALL = "all"
SCOPES = (*LANGUAGES, ALL)


@dataclass
class Score:
    """The counts behind one row of the report."""

    labels: int = 0
    recalled: int = 0
    findings: int = 0
    correct: int = 0

    @property
    def recall(self) -> float | None:
        return self.recalled / self.labels if self.labels else None

    @property
    def precision(self) -> float | None:
        return self.correct / self.findings if self.findings else None


@dataclass
class PiiResult:
    """Scores by entity type, then by language or ``all``; every scope of every type."""

    postings: int
    scores: dict[str, dict[str, Score]] = field(default_factory=lambda: {})

    def score(self, entity_type: str, scope: str) -> Score:
        by_scope = self.scores.setdefault(entity_type, {s: Score() for s in SCOPES})
        return by_scope[scope]


def _covered(label: PiiLabel, findings: Sequence[Finding]) -> bool:
    position = label.start
    for finding in sorted(findings, key=lambda f: f.start):
        if finding.start <= position < finding.end:
            position = finding.end
        if position >= label.end:
            return True
    return False


def _overlaps(finding: Finding, labels: Iterable[PiiLabel]) -> bool:
    return any(finding.start < label.end and label.start < finding.end for label in labels)


def evaluate(detector: Detector, postings: Iterable[Posting]) -> PiiResult:
    """Run ``detector`` over every posting's text and score its findings against the labels."""
    result = PiiResult(postings=0)
    for entity_type in ENTITY_TYPES:
        result.score(entity_type, ALL)
    for posting in postings:
        result.postings += 1
        findings = detector.detect(posting.text)
        for entity_type in sorted({*(f.entity_type for f in findings), *ENTITY_TYPES}):
            labels = [label for label in posting.pii if label.entity_type == entity_type]
            found = [f for f in findings if f.entity_type == entity_type]
            recalled = sum(_covered(label, found) for label in labels)
            correct = sum(_overlaps(finding, labels) for finding in found)
            for scope in (posting.language, ALL):
                score = result.score(entity_type, scope)
                score.labels += len(labels)
                score.recalled += recalled
                score.findings += len(found)
                score.correct += correct
    return result


Metrics = dict[str, dict[str, dict[str, float | None]]]


class BaselineError(ValueError):
    """A baseline file that cannot be read as one."""


@dataclass(frozen=True)
class Baseline:
    """What the eval must keep: the metrics measured once, minus ``tolerance``.

    It names the corpus it was measured on by the SHA-256 of the corpus file; on any other
    corpus it says nothing, and the corpus change has to move it (ADR-0008). ``models``
    records the spaCy models it was measured with.
    """

    corpus_sha256: str
    tolerance: float
    models: tuple[str, ...]
    metrics: Metrics

    def to_json(self) -> str:
        document = {
            "dataset": "pii",
            "corpus_sha256": self.corpus_sha256,
            "tolerance": self.tolerance,
            "models": list(self.models),
            "metrics": self.metrics,
        }
        return json.dumps(document, indent=2, ensure_ascii=False) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "Baseline":
        try:
            document = json.loads(text)
            if document["dataset"] != "pii":
                raise BaselineError("not a PII baseline")
            tolerance = float(document["tolerance"])
            if not 0 <= tolerance < 1:
                raise BaselineError(f"tolerance {tolerance} is not between 0 and 1")
            metrics: Metrics = {
                str(entity_type): {
                    str(scope): {
                        name: None if values[name] is None else float(values[name])
                        for name in ("recall", "precision")
                    }
                    for scope, values in by_scope.items()
                }
                for entity_type, by_scope in document["metrics"].items()
            }
            return cls(
                corpus_sha256=str(document["corpus_sha256"]),
                tolerance=tolerance,
                models=tuple(str(model) for model in document["models"]),
                metrics=metrics,
            )
        except (ValueError, KeyError, TypeError, AttributeError) as problem:
            raise BaselineError(f"not a valid PII baseline: {problem!r}") from problem


def measured(result: PiiResult) -> Metrics:
    """Recall and precision per entity type and scope, rounded to four places."""

    def rounded(value: float | None) -> float | None:
        return None if value is None else round(value, 4)

    return {
        entity_type: {
            scope: {"recall": rounded(score.recall), "precision": rounded(score.precision)}
            for scope, score in by_scope.items()
        }
        for entity_type, by_scope in result.scores.items()
    }


def compare(result: PiiResult, baseline: Baseline) -> tuple[list[str], list[str]]:
    """Metrics below the baseline minus its tolerance, and metrics above it plus tolerance.

    Where the baseline had no findings of a type (an entity type the detector newly
    reports, say), any wrong finding now is a failure.
    """
    failures: list[str] = []
    improvements: list[str] = []
    for entity_type, by_scope in measured(result).items():
        for scope, values in by_scope.items():
            expected = baseline.metrics.get(entity_type, {}).get(scope, {})
            for name, value in values.items():
                where = f"{entity_type} {scope} {name}"
                minimum = expected.get(name)
                if minimum is None:
                    # No labels (recall) or no findings (precision) when it was measured.
                    # Labels are fixed by the corpus; findings that are new must be right.
                    if name == "precision" and value is not None and value < 1:
                        failures.append(f"{where} {value:.4f}: the baseline had no findings")
                    continue
                if value is None:
                    failures.append(f"{where} cannot be measured (baseline {minimum:.4f})")
                elif value < minimum - baseline.tolerance:
                    failures.append(
                        f"{where} {value:.4f} is below the baseline {minimum:.4f} "
                        f"minus {baseline.tolerance}"
                    )
                elif value > minimum + baseline.tolerance:
                    improvements.append(f"{where} {value:.4f} (baseline {minimum:.4f})")
    return failures, improvements


def report(result: PiiResult, baseline: Baseline | None = None) -> str:
    """The result as a table, with the baseline's values next to the measured ones."""
    base = {} if baseline is None else baseline.metrics
    header = (
        f"{'entity type':<15} {'lang':<4} {'labels':>6} {'found':>6} {'recall':>7} "
        f"{'base':>5} {'precision':>9} {'base':>5}"
    )
    lines = [f"PII eval over {result.postings} postings", "", header]
    for entity_type, by_scope in result.scores.items():
        for scope, score in by_scope.items():
            expected = base.get(entity_type, {}).get(scope, {})
            lines.append(
                f"{entity_type:<15} {scope:<4} {score.labels:>6} {score.findings:>6} "
                f"{_cell(score.recall):>7} {_cell(expected.get('recall')):>5} "
                f"{_cell(score.precision):>9} {_cell(expected.get('precision')):>5}"
            )
    return "\n".join(lines) + "\n"


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"
