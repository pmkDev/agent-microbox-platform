"""Import a job-radar snapshot as a local corpus for the RAG agent (spec user story 12).

job-radar's CLI (``job-radar snapshot``, ``apps/cli/src/snapshot.ts``) writes
``.job-radar/snapshot.json``: ``fetchedAt``, the run's ``sources`` and ``jobs``, and
``credits``. Each job is a ``JobSummary`` (``packages/core/src/posting.ts``): ``id``,
``source``, ``company``, ``title``, ``locations``, ``workModel``, ``url`` and optionally
``department``, ``team``, ``employmentType``, ``postedOn``, ``compensation``, and, where a
source gives it, ``descriptionText``. Everything else in the snapshot is ignored.

These are real postings. They go only to an ignored local folder and into the local
cluster, never into the repository, and nothing here prints or logs their text: messages
name positions and counts, never values. They carry no PII labels, so they are never part
of the PII eval.

::

    amp-corpus-import-job-radar SNAPSHOT --output local/corpus/job-radar.jsonl.gz
"""

import argparse
import gzip
import hashlib
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from amp_corpus import Posting, dumps

#: The posting id prefix of imported postings; the rest is a digest of job-radar's id.
ID_PREFIX = "jr-"
_REMOTE_POLICIES = {"remote": "remote", "hybrid": "hybrid", "on-site": "onsite"}
_GENDER_MARKER = re.compile(r"\((?:[mwdfx]|all)(?:\s*/\s*[mwdfx]){0,3}\)|\w[:*]innen\b|\w[:*]in\b")
_GERMAN = frozenset(
    [
        "und",
        "der",
        "die",
        "das",
        "für",
        "mit",
        "im",
        "am",
        "bei",
        "zur",
        "zum",
        "von",
        "wir",
        "sie",
        "ein",
        "eine",
        "oder",
        "auf",
        "unser",
        "unsere",
        "ihre",
    ]
)
_ENGLISH = frozenset(
    [
        "and",
        "the",
        "for",
        "with",
        "we",
        "you",
        "our",
        "to",
        "of",
        "in",
        "a",
        "at",
        "your",
        "who",
        "are",
        "is",
    ]
)
_WORDS = re.compile(r"\w+")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_REPLACEMENT = "\ufffd"


def _clean(value: str) -> str:
    """Replace lone UTF-16 surrogates so the text can be written as UTF-8."""
    return _SURROGATE.sub(_REPLACEMENT, value)


class SnapshotError(ValueError):
    """The document is not a job-radar snapshot. The message never quotes its content."""


@dataclass(frozen=True)
class Imported:
    """The postings, and how many jobs were left out as malformed or as duplicates."""

    postings: tuple[Posting, ...]
    skipped: int
    duplicates: int


def _text_field(job: dict[str, Any], name: str) -> str | None:
    value = job.get(name)
    return _clean(value.strip()) if isinstance(value, str) and value.strip() else None


def _language(*texts: str) -> str:
    joined = " ".join(texts)
    if _GENDER_MARKER.search(joined):
        return "de"
    words = [word.lower() for word in _WORDS.findall(joined)]
    german = sum(word in _GERMAN for word in words)
    english = sum(word in _ENGLISH for word in words)
    return "de" if german > english else "en"


def _posting(job: dict[str, Any]) -> Posting | None:
    job_id, title, company, url = (
        _text_field(job, name) for name in ("id", "title", "company", "url")
    )
    if job_id is None or title is None or company is None or url is None:
        return None
    raw_locations = job.get("locations")
    locations = (
        [
            _clean(item.strip())
            for item in cast(list[Any], raw_locations)
            if isinstance(item, str) and item.strip()
        ]
        if isinstance(raw_locations, list)
        else []
    )
    work_model = job.get("workModel")
    remote_policy = (
        _REMOTE_POLICIES.get(work_model, "unknown") if isinstance(work_model, str) else "unknown"
    )
    location = ", ".join(locations)
    description = _text_field(job, "descriptionText") or ""
    details = [
        (label, _text_field(job, name))
        for label, name in (
            ("Department", "department"),
            ("Team", "team"),
            ("Employment type", "employmentType"),
            ("Compensation", "compensation"),
            ("Posted on", "postedOn"),
        )
    ]
    lines = [title, " · ".join(part for part in (company, location, remote_policy) if part)]
    lines += [f"{label}: {value}" for label, value in details if value is not None]
    lines.append(f"Posting: {url}")
    if description:
        lines += ["", description]
    return Posting(
        id=ID_PREFIX + hashlib.sha256(job_id.encode()).hexdigest()[:12],
        language=_language(title, location, description, *(v for _, v in details if v)),
        title=title,
        company=company,
        location=location,
        remote_policy=remote_policy,
        salary=None,
        description=description,
        tasks=(),
        requirements=(),
        contact="",
        text="\n".join(lines),
        pii=(),
    )


def import_snapshot(document: object) -> Imported:
    """The postings of a parsed ``snapshot.json``, in the snapshot's order.

    A job without an id, title, company or URL is skipped, and a job listed twice (the
    same job-radar id) is kept once. Raises :class:`SnapshotError` if ``document`` has no
    ``jobs`` list, or no job in it can be imported.
    """
    if not isinstance(document, dict):
        raise SnapshotError("a job-radar snapshot is a JSON object")
    jobs = cast(dict[str, Any], document).get("jobs")
    if not isinstance(jobs, list):
        raise SnapshotError('a job-radar snapshot has a "jobs" list')
    postings: list[Posting] = []
    seen: set[str] = set()
    skipped = duplicates = 0
    for job in cast(list[Any], jobs):
        posting = _posting(cast(dict[str, Any], job)) if isinstance(job, dict) else None
        if posting is None:
            skipped += 1
        elif posting.id in seen:
            duplicates += 1
        else:
            seen.add(posting.id)
            postings.append(posting)
    if not postings:
        raise SnapshotError("the snapshot holds no job that can be imported")
    return Imported(tuple(postings), skipped, duplicates)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="amp-corpus-import-job-radar",
        description="Import a job-radar snapshot as a gzip-compressed corpus (JSON lines).",
    )
    parser.add_argument("snapshot", type=Path, help="job-radar's snapshot.json; - for stdin")
    parser.add_argument("--output", required=True, help="the corpus file to write; - for stdout")
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read() if str(args.snapshot) == "-" else args.snapshot.read_bytes()
    except OSError as error:
        print(
            f"amp-corpus-import-job-radar: cannot read the snapshot ({error.strerror})",
            file=sys.stderr,
        )
        return 2
    try:
        imported = import_snapshot(json.loads(raw))
    except ValueError as error:  # SnapshotError, or not JSON at all
        reason = str(error) if isinstance(error, SnapshotError) else "it is not JSON"
        print(f"amp-corpus-import-job-radar: not a job-radar snapshot: {reason}", file=sys.stderr)
        return 2
    compressed = gzip.compress(dumps(imported.postings).encode(), mtime=0)
    if args.output == "-":
        sys.stdout.buffer.write(compressed)
    else:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(compressed)
    print(
        f"amp-corpus-import-job-radar: {len(imported.postings)} postings imported, "
        f"{imported.skipped} malformed jobs and {imported.duplicates} duplicates left out",
        file=sys.stderr,
    )
    return 0
