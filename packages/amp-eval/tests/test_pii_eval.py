"""``amp eval pii`` at its seam: a corpus and a detector in, metrics and a verdict out.

The detector here is scripted: it reports the substrings it was given, wherever they occur.
The deployed detector runs over the committed corpus in CI (``amp eval pii``), which is the
gate itself; these tests pin how its findings are scored and compared with the baseline.
"""

import hashlib
import io
import json
import re
from collections.abc import Mapping
from pathlib import Path

import pytest
from amp_corpus import ENTITY_TYPES, PiiLabel, Posting, corpus_file, dumps
from amp_eval.cli import default_baseline, main
from amp_eval.pii import Baseline
from amp_pii_service.detection import Finding

GERMAN = "Kontakt: Lena Brandt, Tel. 030 1234567, lena@brandt.example.com"
ENGLISH = "Call Tom Hartley on 020 7946 0123. Ref 2026-0001."


class ScriptedDetector:
    """Finds each given substring wherever it occurs, as the given entity type."""

    def __init__(self, finds: Mapping[str, str]) -> None:
        self.finds = finds

    def detect(self, text: str) -> list[Finding]:
        findings = [
            Finding(match.start(), match.end(), entity_type, "xx", 1.0)
            for value, entity_type in self.finds.items()
            for match in re.finditer(re.escape(value), text)
        ]
        return sorted(findings, key=lambda f: f.start)


def posting(id_: str, language: str, text: str, planted: Mapping[str, str]) -> Posting:
    pii = tuple(
        sorted(
            (
                PiiLabel(entity_type, text.index(value), text.index(value) + len(value), value)
                for value, entity_type in planted.items()
            ),
            key=lambda label: label.start,
        )
    )
    return Posting(
        id=id_,
        language=language,
        title="t",
        company="c",
        location="l",
        remote_policy="onsite",
        salary=None,
        description="",
        tasks=(),
        requirements=(),
        contact="",
        text=text,
        pii=pii,
    )


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    path = tmp_path / "postings.jsonl"
    german = {
        "Lena Brandt": "PERSON",
        "030 1234567": "PHONE_NUMBER",
        "lena@brandt.example.com": "EMAIL_ADDRESS",
    }
    english = {"Tom Hartley": "PERSON", "020 7946 0123": "PHONE_NUMBER"}
    path.write_text(
        dumps([posting("de-001", "de", GERMAN, german), posting("en-001", "en", ENGLISH, english)])
    )
    return path


#: Finds only the given name in German (not the whole name), misses the English phone
#: number and takes the reference number for one.
GOOD = ScriptedDetector(
    {
        "Lena": "PERSON",
        "030 1234567": "PHONE_NUMBER",
        "lena@brandt.example.com": "EMAIL_ADDRESS",
        "Tom Hartley": "PERSON",
        "2026-0001": "PHONE_NUMBER",
    }
)


def amp_eval(*argv: str, detector: ScriptedDetector | None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), detector=detector, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def rows(report: str) -> dict[tuple[str, str], tuple[str, str]]:
    """``(entity type, language) -> (recall, precision)`` from the printed table."""
    table: dict[tuple[str, str], tuple[str, str]] = {}
    for line in report.splitlines():
        cells = line.split()
        if len(cells) >= 6 and cells[0].isupper() and cells[1] in ("de", "en", "all"):
            table[(cells[0], cells[1])] = (cells[4], cells[6])
    return table


def test_prints_recall_and_precision_per_entity_type_and_language(
    corpus: Path, tmp_path: Path
) -> None:
    baseline = tmp_path / "pii.json"

    code, out, _ = amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(baseline), "--write-baseline",
        detector=GOOD,
    )  # fmt: skip

    assert code == 0
    table = rows(out)
    assert table[("PERSON", "de")] == ("0.00", "1.00")  # "Lena" leaves "Brandt" readable
    assert table[("PERSON", "en")] == ("1.00", "1.00")
    assert table[("PERSON", "all")] == ("0.50", "1.00")
    assert table[("PHONE_NUMBER", "de")] == ("1.00", "1.00")
    assert table[("PHONE_NUMBER", "en")] == ("0.00", "0.00")
    assert table[("EMAIL_ADDRESS", "de")] == ("1.00", "1.00")
    assert table[("EMAIL_ADDRESS", "en")] == ("-", "-")
    assert table[("IBAN_CODE", "all")] == ("-", "-")
    written = json.loads(baseline.read_text())
    assert written["metrics"]["PERSON"]["de"] == {"recall": 0.0, "precision": 1.0}


@pytest.fixture
def baseline(corpus: Path, tmp_path: Path) -> Path:
    """A baseline measured with :data:`GOOD` on :func:`corpus`, tolerance 0.01."""
    path = tmp_path / "pii.json"
    amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(path), "--write-baseline",
        "--tolerance", "0.01", detector=GOOD,
    )  # fmt: skip
    return path


def test_passes_when_every_metric_holds_its_baseline(corpus: Path, baseline: Path) -> None:
    code, out, _ = amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(baseline), detector=GOOD
    )

    assert code == 0
    assert "PASS" in out
    assert rows(out)[("PERSON", "en")] == ("1.00", "1.00")


def test_fails_below_the_baseline_and_names_the_metric(corpus: Path, baseline: Path) -> None:
    worse = ScriptedDetector({**GOOD.finds, "Tom": "PERSON", "Tom Hartley": "IBAN_CODE"})

    code, out, _ = amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(baseline), detector=worse
    )

    assert code == 1
    assert "FAIL: PERSON en recall 0.0000 is below the baseline 1.0000 minus 0.01" in out
    assert "FAIL: IBAN_CODE en precision 0.0000: the baseline had no findings" in out


def test_a_drop_within_the_tolerance_passes(corpus: Path, tmp_path: Path) -> None:
    lenient = tmp_path / "lenient.json"
    amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(lenient), "--write-baseline",
        "--tolerance", "0.6", detector=GOOD,
    )  # fmt: skip
    worse = ScriptedDetector({**GOOD.finds, "Kontakt": "PHONE_NUMBER"})

    code, out, _ = amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(lenient), detector=worse
    )

    assert code == 0, out
    assert rows(out)[("PHONE_NUMBER", "de")] == ("1.00", "0.50")


def test_a_baseline_measured_on_another_corpus_fails(
    corpus: Path, baseline: Path, tmp_path: Path
) -> None:
    changed = tmp_path / "changed.jsonl"
    changed.write_text(corpus.read_text().replace("Ref 2026-0001", "Ref 2026-0002"))

    code, out, _ = amp_eval(
        "pii", "--corpus", str(changed), "--baseline", str(baseline), detector=GOOD
    )

    assert code == 1
    assert "measured on another corpus" in out


def test_without_a_baseline_it_cannot_run(corpus: Path, tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"

    code, _, err = amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(missing), detector=GOOD
    )

    assert code == 2
    assert "--write-baseline" in err
    assert not missing.exists()


def test_without_the_spacy_models_it_says_how_to_install_them(
    corpus: Path, baseline: Path, tmp_path: Path
) -> None:
    code, _, err = amp_eval(
        "pii", "--corpus", str(corpus), "--baseline", str(baseline),
        "--models-dir", str(tmp_path / "no-models"), detector=None,
    )  # fmt: skip

    assert code == 2
    assert "amp-pii-models install" in err


def test_the_committed_baseline_was_measured_on_the_committed_corpus() -> None:
    committed = Baseline.from_json(default_baseline().read_text(encoding="utf-8"))

    assert committed.corpus_sha256 == hashlib.sha256(corpus_file().read_bytes()).hexdigest()
    assert set(committed.metrics) >= set(ENTITY_TYPES)
