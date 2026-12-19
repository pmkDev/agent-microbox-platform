"""PII detection: Presidio's analyzer with spaCy models for German and English.

Each text is analysed in one language, chosen by :func:`guess_language`: running both
models on every text doubles the false positives (the German model tags English
sentences such as "Say hello." as a person). The recognizers are built explicitly, not
taken from Presidio's default registry, so that the set is known and no recognizer
reaches the network (Presidio's e-mail recognizer validates domains with ``tldextract``,
which by default downloads the public suffix list; here it uses the bundled snapshot).
"""

import threading
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from presidio_analyzer import AnalyzerEngine, EntityRecognizer, RecognizerRegistry
from presidio_analyzer.nlp_engine import NlpEngineProvider
from presidio_analyzer.predefined_recognizers import (
    CreditCardRecognizer,
    EmailRecognizer,
    IbanRecognizer,
    IpRecognizer,
    PhoneRecognizer,
    SpacyRecognizer,
)
from spacy.lang.de.stop_words import STOP_WORDS as GERMAN_STOP_WORDS
from spacy.lang.en.stop_words import STOP_WORDS as ENGLISH_STOP_WORDS
from tldextract import TLDExtract

from amp_pii_service.models import model_dir, pinned_models

LANGUAGES = ("en", "de")

#: What the service pseudonymizes by default. Left out on purpose: LOCATION (city names
#: are rarely identifying alone, and the small models tag many ordinary words as places),
#: ORGANIZATION, DATE_TIME, NRP and URL (code and prompts are full of them).
DEFAULT_ENTITIES = (
    "PERSON",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "IBAN_CODE",
    "CREDIT_CARD",
    "IP_ADDRESS",
)
DEFAULT_SCORE_THRESHOLD = 0.35

_PHONE_CONTEXT = ["phone", "number", "telephone", "cell", "mobile", "call", "tel", "telefon"]
_PHONE_CONTEXT_DE = ["telefon", "tel", "handy", "mobil", "nummer", "rufnummer", "anrufen"]
_ONLY_GERMAN = frozenset(GERMAN_STOP_WORDS) - frozenset(ENGLISH_STOP_WORDS)
_ONLY_ENGLISH = frozenset(ENGLISH_STOP_WORDS) - frozenset(GERMAN_STOP_WORDS)


@dataclass(frozen=True)
class Finding:
    """One detected value: where it is in the text, its entity type and the language used."""

    start: int
    end: int
    entity_type: str
    language: str
    score: float


class Detector(Protocol):
    """Finds PII in a text. Findings never overlap and are sorted by position."""

    def detect(self, text: str) -> list[Finding]: ...


def guess_language(text: str) -> str:
    """``de`` if the text has more German-only than English-only stop words, else ``en``.

    Stop words are spaCy's own lists, so this needs no language-identification model.
    It is deterministic, and English wins ties (texts without stop words, such as names).
    """
    words = [word.strip(".,;:!?()[]{}\"'").lower() for word in text.split()]
    german = sum(word in _ONLY_GERMAN for word in words)
    english = sum(word in _ONLY_ENGLISH for word in words)
    return "de" if german > english else "en"


class _OfflineEmailRecognizer(EmailRecognizer):
    """Presidio's e-mail recognizer, validating domains against the bundled suffix list."""

    _extract = TLDExtract(cache_dir=None, suffix_list_urls=())

    def validate_result(self, pattern_text: str) -> bool:
        return self._extract(pattern_text).fqdn != ""


def _recognizers(language: str) -> list[EntityRecognizer]:
    phone_context = _PHONE_CONTEXT_DE if language == "de" else _PHONE_CONTEXT
    return [
        SpacyRecognizer(supported_language=language, supported_entities=["PERSON"]),
        _OfflineEmailRecognizer(supported_language=language),
        PhoneRecognizer(supported_language=language, context=phone_context),
        IbanRecognizer(supported_language=language),
        CreditCardRecognizer(supported_language=language),
        IpRecognizer(supported_language=language),
    ]


def resolve_overlaps(findings: Sequence[Finding]) -> list[Finding]:
    """Keep non-overlapping findings: the higher score wins, then the longer span."""
    kept: list[Finding] = []
    for finding in sorted(findings, key=lambda f: (-f.score, -(f.end - f.start), f.start)):
        if all(finding.end <= other.start or finding.start >= other.end for other in kept):
            kept.append(finding)
    return sorted(kept, key=lambda f: f.start)


class PresidioDetector:
    """Presidio with the pinned spaCy models for German and English, limited to ``entities``.

    The models are loaded from ``models_dir``, where ``amp-pii-models install`` put them
    (see :mod:`amp_pii_service.models`). Loading takes a few seconds, so build one
    detector per process. Calls are serialised: spaCy pipelines are not documented as
    thread-safe.
    """

    def __init__(
        self,
        models_dir: Path,
        entities: Collection[str] = DEFAULT_ENTITIES,
        score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    ) -> None:
        paths = {pin.language: model_dir(models_dir, pin) for pin in pinned_models()}
        missing = [str(paths[language]) for language in LANGUAGES if not paths[language].is_dir()]
        if missing:
            raise FileNotFoundError(f"spaCy models not installed: {', '.join(missing)}")
        provider = NlpEngineProvider(
            nlp_configuration={
                "nlp_engine_name": "spacy",
                "models": [
                    {"lang_code": language, "model_name": str(paths[language])}
                    for language in LANGUAGES
                ],
            }
        )
        registry = RecognizerRegistry(
            recognizers=[r for language in LANGUAGES for r in _recognizers(language)],
            supported_languages=list(LANGUAGES),
        )
        self._analyzer = AnalyzerEngine(
            nlp_engine=provider.create_engine(),
            registry=registry,
            supported_languages=list(LANGUAGES),
        )
        self._entities = list(entities)
        self._threshold = score_threshold
        self._lock = threading.Lock()

    def detect(self, text: str) -> list[Finding]:
        if not text.strip():
            return []
        language = guess_language(text)
        with self._lock:
            results = self._analyzer.analyze(
                text,
                language=language,
                entities=self._entities,
                score_threshold=self._threshold,
            )
        return resolve_overlaps(
            [
                Finding(r.start, r.end, r.entity_type, language, r.score)
                for r in results
                if r.end > r.start
            ]
        )
