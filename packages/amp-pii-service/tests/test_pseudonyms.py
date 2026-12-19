"""The pseudonym format: what a streaming re-identifier may hold back."""

import pytest
from amp_pii_service.pseudonyms import (
    MAX_ENTITY_TYPE_LENGTH,
    MAX_LENGTH,
    PATTERN,
    could_become_pseudonym,
    new_pseudonym,
)

LONGEST_TYPE = "A_" * (MAX_ENTITY_TYPE_LENGTH // 2 - 1) + "AB"


@pytest.mark.parametrize("entity_type", ["PERSON", "EMAIL_ADDRESS", "A", "A_", LONGEST_TYPE])
def test_every_proper_prefix_of_a_pseudonym_could_become_one(entity_type: str) -> None:
    pseudonym = new_pseudonym(entity_type)

    assert PATTERN.fullmatch(pseudonym)
    assert len(pseudonym) <= MAX_LENGTH
    assert all(could_become_pseudonym(pseudonym[:end]) for end in range(len(pseudonym)))
    assert not could_become_pseudonym(pseudonym)


def test_the_longest_pseudonym_is_max_length_long() -> None:
    assert len(new_pseudonym(LONGEST_TYPE)) == MAX_LENGTH == 43


@pytest.mark.parametrize(
    "text",
    [
        "x",
        "[x",
        "[[x",
        "[[ ",
        "[[_",
        "[[PERSON]",
        "[[PERSON_A2",
        "[[PERSON_k7m2qx2",
        "[[PERSON_k7m2qx]x",
        "[[PERSON_k7m2qx] ",
        "[[PERSON_k7m0",
        "[[" + "A" * (MAX_ENTITY_TYPE_LENGTH + 1),
        "[[" + "A" * (MAX_ENTITY_TYPE_LENGTH + 1) + "_k",
        "[[[",
    ],
)
def test_text_that_no_continuation_makes_a_pseudonym_is_released(text: str) -> None:
    assert not could_become_pseudonym(text)
