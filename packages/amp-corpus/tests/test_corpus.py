"""The committed corpus: reproducible from its generator, invented, and labelled exactly."""

import re
from collections import Counter

import pytest
from amp_corpus import (
    ENTITY_TYPES,
    LANGUAGES,
    PiiLabel,
    Posting,
    corpus_file,
    dumps,
    load_postings,
)
from amp_corpus.generate import generate


@pytest.fixture(scope="module")
def postings() -> list[Posting]:
    return load_postings()


def labels(postings: list[Posting], entity_type: str, language: str | None = None) -> list[str]:
    return [
        label.value
        for posting in postings
        if language in (None, posting.language)
        for label in posting.pii
        if label.entity_type == entity_type
    ]


def test_the_committed_corpus_is_exactly_what_the_seeded_generator_produces() -> None:
    assert corpus_file().read_text(encoding="utf-8") == dumps(generate())


def test_about_200_postings_roughly_half_german_half_english(postings: list[Posting]) -> None:
    languages = Counter(p.language for p in postings)

    assert 180 <= len(postings) <= 220
    assert set(languages) == set(LANGUAGES)
    assert all(80 <= languages[language] <= 120 for language in LANGUAGES)
    assert len({p.id for p in postings}) == len(postings)


def test_every_label_marks_exactly_its_value_and_labels_never_overlap(
    postings: list[Posting],
) -> None:
    for posting in postings:
        previous_end = 0
        for label in posting.pii:
            assert label.entity_type in ENTITY_TYPES
            assert posting.text[label.start : label.end] == label.value, posting.id
            assert label.start >= previous_end, posting.id
            previous_end = label.end


def test_both_languages_plant_every_entity_type_and_some_postings_name_nobody(
    postings: list[Posting],
) -> None:
    for language in LANGUAGES:
        assert all(len(labels(postings, t, language)) >= 25 for t in ENTITY_TYPES), language
        some = [p for p in postings if p.language == language]
        nobody = [p for p in some if not any(label.entity_type == "PERSON" for label in p.pii)]
        assert 3 <= len(nobody) <= len(some) // 3


def test_every_email_address_is_labelled_and_on_a_reserved_domain(
    postings: list[Posting],
) -> None:
    reserved = re.compile(r"(^|\.)example\.(com|org|net)$")
    for posting in postings:
        spans = [(s.start, s.end) for s in posting.pii if s.entity_type == "EMAIL_ADDRESS"]
        for match in re.finditer(r"[\w.+-]+@[\w.-]+\w", posting.text):
            assert any(start <= match.start() and match.end() <= end for start, end in spans)
    for email in labels(postings, "EMAIL_ADDRESS"):
        domain = re.split(r"@| \(at\) | \[at\] ", email)[-1]
        assert reserved.search(domain), email


def test_every_iban_passes_its_check_but_names_no_german_bank(postings: list[Posting]) -> None:
    ibans = labels(postings, "IBAN_CODE")
    for iban in ibans:
        compact = iban.replace(" ", "")
        assert re.fullmatch(r"DE\d{20}", compact), iban
        assert int(compact[4:] + "1314" + compact[2:4]) % 97 == 1, iban  # ISO 7064 mod 97-10
        assert compact[4] == "0", iban  # a German bank code starts with its clearing area, 1-8
    assert any(" " in iban for iban in ibans)
    assert any(" " not in iban for iban in ibans)


def test_uk_phone_numbers_are_from_ofcoms_drama_ranges(postings: list[Posting]) -> None:
    drama = re.compile(r"2079460\d{3}|(113|114|116|117|118|121|131|141|161|191)4960\d{3}")
    phones = labels(postings, "PHONE_NUMBER", "en")
    assert phones
    for phone in phones:
        national = re.sub(r"\D", "", phone.replace("(0)", "")).removeprefix("44").lstrip("0")
        assert drama.fullmatch(national), phone


def test_german_phone_numbers_are_bundesnetzagentur_drama_numbers(
    postings: list[Posting],
) -> None:
    # 030 23125 000-999, 0171 39200 00-99, or a 0 right after the area code.
    drama = re.compile(r"3023125\d{3}|17139200\d{2}|(40|89|69|221|711|341|351|511)0\d{6,7}")
    phones = labels(postings, "PHONE_NUMBER", "de")
    assert phones
    for phone in phones:
        digits = re.sub(r"\D", "", phone.replace("(0)", ""))
        national = digits.removeprefix("49") if phone.startswith("+") else digits[1:]
        assert drama.fullmatch(national), phone


def test_names_are_planted_in_varied_forms_and_positions(postings: list[Posting]) -> None:
    german = labels(postings, "PERSON", "de")
    assert any(re.search("[äöüßı]", name, re.IGNORECASE) for name in german)
    assert any("-" in name for name in german)
    assert any(name.startswith("von ") for name in german)
    assert any("'" in name for name in labels(postings, "PERSON", "en"))
    names: list[tuple[Posting, PiiLabel]] = [
        (p, label) for p in postings for label in p.pii if label.entity_type == "PERSON"
    ]
    before = [p.text[: label.start] for p, label in names]
    preceding = (
        r"\b(Frau|Herrn?)( Dr\.)? $",  # surname only, after a German form of address
        r"\b(Ms|Mr|Dr) $",
        r"Viele Grüße\n$",  # signature
        r"Cheers,\n$",
        r"sagt $",  # quote
        r"says $",
        r"Ich bin $",  # self-introduction
        r"I'm $",
    )
    for pattern in preceding:
        assert any(re.search(pattern, text) for text in before), pattern
