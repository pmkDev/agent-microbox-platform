"""Importing a job-radar snapshot (``job-radar snapshot``'s ``snapshot.json``) as a corpus.

The fixture is invented, in job-radar's format (``apps/cli/src/snapshot.ts``: the run
result's ``jobs``, each a ``JobSummary`` of ``packages/core/src/posting.ts``, plus
``fetchedAt``, ``sources`` and ``credits``).
"""

import json
from pathlib import Path
from typing import Any, cast

import pytest
from amp_corpus import LANGUAGES, load_postings
from amp_corpus.job_radar import SnapshotError, import_snapshot, main

FIXTURE = Path(__file__).parent / "fixtures" / "job-radar-snapshot.json"


def snapshot() -> object:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_every_well_formed_job_becomes_one_posting() -> None:
    imported = import_snapshot(snapshot())

    assert [p.title for p in imported.postings] == [
        "Senior Backend Engineer (m/w/d)",
        "Data Analyst",
        "Pflegefachkraft für die Tagespflege",
        "Werkstudent:in Verwaltung",
    ]
    # One job without a company, one that is no object, one listed twice.
    assert imported.skipped == 2
    assert imported.duplicates == 1


def test_a_posting_text_holds_what_the_snapshot_says_about_the_job() -> None:
    first = import_snapshot(snapshot()).postings[0]

    assert first.company == "Lichtfeld Robotik GmbH"
    assert first.location == "Nebelstadt, Remote (Deutschland)"
    assert first.remote_policy == "hybrid"
    for part in (
        "Senior Backend Engineer (m/w/d)",
        "Lichtfeld Robotik GmbH",
        "Nebelstadt",
        "68.000 bis 82.000 € pro Jahr",
        "Plattform",
        "Vollzeit",
        "2026-12-01",
        "https://boards.example.com/lichtfeld/jobs/4100001",
    ):
        assert part in first.text


def test_a_full_text_in_the_snapshot_is_kept() -> None:
    analyst = import_snapshot(snapshot()).postings[1]

    assert analyst.description.startswith("We are looking for a data analyst")
    assert analyst.description in analyst.text
    assert analyst.remote_policy == "remote"


def test_ids_are_stable_unique_and_reveal_nothing_of_the_job() -> None:
    first = import_snapshot(snapshot()).postings
    again = import_snapshot(snapshot()).postings

    ids = [p.id for p in first]
    assert ids == [p.id for p in again]
    assert len(set(ids)) == len(ids)
    assert all(i.startswith("jr-") and len(i) == 15 for i in ids)
    assert not any("greenhouse" in i or "personio" in i for i in ids)


def test_the_language_is_guessed_from_the_job() -> None:
    languages = [p.language for p in import_snapshot(snapshot()).postings]

    assert languages == ["de", "en", "de", "de"]
    assert set(languages) <= set(LANGUAGES)


def test_imported_postings_carry_no_pii_labels() -> None:
    # Real postings are not labelled; they are never part of the PII eval.
    assert all(p.pii == () for p in import_snapshot(snapshot()).postings)


@pytest.mark.parametrize(
    "document",
    [[], {"fetchedAt": "2026-12-18T09:30:00.000Z"}, {"jobs": "many"}, {"jobs": []}],
    ids=["not-an-object", "no-jobs", "jobs-not-a-list", "no-job-at-all"],
)
def test_a_document_that_is_no_snapshot_is_refused(document: object) -> None:
    with pytest.raises(SnapshotError):
        import_snapshot(document)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_unicode_line_breaks_survive_import_and_reload(tmp_path: Path, separator: str) -> None:
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    description = f"Your tasks{separator}Your profile"
    document["jobs"][0]["descriptionText"] = description
    source = tmp_path / "snapshot.json"
    source.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "corpus.jsonl.gz"

    assert main([str(source), "--output", str(output)]) == 0

    postings = load_postings(output)
    assert len(postings) == 4
    assert postings[0].description == description
    assert description in postings[0].text


def test_the_command_writes_a_compressed_corpus_and_prints_no_posting_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "local" / "corpus" / "job-radar.jsonl.gz"

    assert main([str(FIXTURE), "--output", str(output)]) == 0

    postings = load_postings(output)
    assert [p.id for p in postings] == [p.id for p in import_snapshot(snapshot()).postings]
    printed = capsys.readouterr()
    assert "4 postings" in printed.err
    for posting in postings:
        assert posting.title not in printed.out + printed.err
        assert posting.company not in printed.out + printed.err


def test_the_command_refuses_a_file_that_is_no_snapshot_without_quoting_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "snapshot.json"
    broken.write_text('{"jobs": "Senior Backend Engineer at Lichtfeld"', encoding="utf-8")

    assert main([str(broken), "--output", str(tmp_path / "out.jsonl.gz")]) == 2

    err = capsys.readouterr().err
    assert "Lichtfeld" not in err
    assert not (tmp_path / "out.jsonl.gz").exists()


def test_a_lone_surrogate_is_replaced_and_the_import_still_succeeds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = cast(dict[str, Any], snapshot())
    document["jobs"][0]["descriptionText"] = "Your tasks \ud83d"
    source = tmp_path / "snapshot.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    output = tmp_path / "job-radar.jsonl.gz"

    assert main([str(source), "--output", str(output)]) == 0

    postings = load_postings(output)
    assert "Your tasks \ufffd" in postings[0].description
    assert "Your tasks \ufffd" in postings[0].text
    printed = capsys.readouterr()
    assert "4 postings" in printed.err
    assert "Your tasks" not in printed.out + printed.err
    assert postings[0].title not in printed.out + printed.err
    assert postings[0].company not in printed.out + printed.err
