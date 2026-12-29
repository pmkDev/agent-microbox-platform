"""The invented corpus (ADR-0008): job postings in German and English with planted PII.

Every posting, company, place and person in it is invented, and every planted PII value is
labelled with its exact character span in the posting's ``text``. The corpus is generated
by :mod:`amp_corpus.generate` (seeded, so it is reproducible) and committed as
``data/postings.jsonl``, one posting per line. The labels double as the PII eval dataset.
"""

import gzip
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from io import StringIO
from pathlib import Path
from typing import Any

LANGUAGES = ("de", "en")
#: The entity types the corpus plants and labels, named as the PII service names them.
ENTITY_TYPES = ("PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "IBAN_CODE")
REMOTE_POLICIES = ("onsite", "hybrid", "remote")


@dataclass(frozen=True)
class PiiLabel:
    """One planted value: ``text[start:end]`` of its posting, and its entity type."""

    entity_type: str
    start: int
    end: int
    value: str


@dataclass(frozen=True)
class Salary:
    """A salary range per year, in whole units of ``currency`` (``EUR`` or ``GBP``)."""

    minimum: int
    maximum: int
    currency: str


@dataclass(frozen=True)
class Posting:
    """One invented job posting.

    ``text`` is the whole posting as a reader sees it; the structured fields repeat parts
    of it. ``pii`` labels every planted value in ``text``, sorted by position.
    """

    id: str
    language: str
    title: str
    company: str
    location: str
    remote_policy: str
    salary: Salary | None
    description: str
    tasks: tuple[str, ...]
    requirements: tuple[str, ...]
    contact: str
    text: str
    pii: tuple[PiiLabel, ...]


def corpus_file() -> Traversable:
    """The committed corpus, ``data/postings.jsonl`` in this package."""
    return resources.files("amp_corpus").joinpath("data", "postings.jsonl")


def dumps(postings: Iterable[Posting]) -> str:
    """The corpus as JSON lines, one posting per line, in the committed format."""
    return "".join(json.dumps(asdict(p), ensure_ascii=False) + "\n" for p in postings)


def loads(text: str) -> list[Posting]:
    """Postings from JSON lines, as :func:`dumps` writes them."""
    # str.splitlines() also splits on Unicode separators inside JSON strings.
    return [_posting(json.loads(line)) for line in StringIO(text, newline=None) if line.strip()]


def load_postings(path: Path | None = None) -> list[Posting]:
    """The postings in ``path``, by default the committed corpus.

    A path ending in ``.gz`` is read as gzip-compressed JSON lines (an imported corpus,
    :mod:`amp_corpus.job_radar`).
    """
    if path is not None and path.suffix == ".gz":
        return loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    source = corpus_file() if path is None else path
    return loads(source.read_text(encoding="utf-8"))


def _posting(fields: dict[str, Any]) -> Posting:
    salary = fields["salary"]
    return Posting(
        id=fields["id"],
        language=fields["language"],
        title=fields["title"],
        company=fields["company"],
        location=fields["location"],
        remote_policy=fields["remote_policy"],
        salary=None if salary is None else Salary(**salary),
        description=fields["description"],
        tasks=tuple(fields["tasks"]),
        requirements=tuple(fields["requirements"]),
        contact=fields["contact"],
        text=fields["text"],
        pii=tuple(PiiLabel(**label) for label in fields["pii"]),
    )
