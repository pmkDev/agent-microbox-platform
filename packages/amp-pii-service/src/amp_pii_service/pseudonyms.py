"""The pseudonym format.

A pseudonym is ``[[<ENTITY_TYPE>_<tag>]]``, for example ``[[PERSON_k7m2qx]]``:

- ``ENTITY_TYPE`` is Presidio's entity type (upper-case letters and ``_``), so the model
  knows what kind of value stands there and answers sensibly ("Dear [[PERSON_k7m2qx]]").
- ``tag`` is six random characters from a 31-letter alphabet (lower case and digits,
  without the look-alikes 0, 1, i, l and o). It is drawn per session, so the same value
  gets a different pseudonym in every session, and pseudonyms of different sessions
  cannot be linked.
- The format is ASCII without quotes, backslashes or ``<``, ``>`` and ``&``. A pseudonym
  therefore reads the same in plain text and inside a JSON string, whatever escaping the
  encoder uses, which matters for streamed tool-call JSON (``input_json_delta``).
- Every pseudonym starts with ``[[`` and is at most :data:`MAX_LENGTH` characters long.
  A streaming re-identifier only has to hold back a suffix that starts with ``[`` and is
  shorter than that, and it can release it as soon as it stops matching :data:`PATTERN`.
"""

import re
import secrets

TAG_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
TAG_LENGTH = 6
#: The longest entity type a pseudonym may name.
MAX_ENTITY_TYPE_LENGTH = 32
PATTERN = re.compile(
    rf"\[\[([A-Z][A-Z_]{{0,{MAX_ENTITY_TYPE_LENGTH - 1}}})_([{TAG_ALPHABET}]{{{TAG_LENGTH}}})\]\]"
)
#: The length of the longest possible pseudonym.
MAX_LENGTH = len("[[") + MAX_ENTITY_TYPE_LENGTH + len("_") + TAG_LENGTH + len("]]")


def new_pseudonym(entity_type: str) -> str:
    """A fresh random pseudonym for a value of ``entity_type``."""
    if PATTERN.fullmatch(f"[[{entity_type}_{'2' * TAG_LENGTH}]]") is None:
        raise ValueError(f"not a valid entity type for a pseudonym: {entity_type!r}")
    tag = "".join(secrets.choice(TAG_ALPHABET) for _ in range(TAG_LENGTH))
    return f"[[{entity_type}_{tag}]]"
