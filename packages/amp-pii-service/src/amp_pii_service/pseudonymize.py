"""Pseudonymize a request and re-identify a response for one session.

A request is pseudonymized in two passes over every text that may carry PII:

1. Each detected value is replaced at the position the detector found it.
2. Every value the session already knows (from this or an earlier request) is replaced
   wherever else it occurs as a whole word, even where the detector missed it this time:
   a name found in the system prompt is also replaced in a tool result without context.

Text that already is a pseudonym is never pseudonymized again.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from starlette.concurrency import run_in_threadpool

from amp_pii_service.detection import Detector, Finding
from amp_pii_service.mapping import MappingStore
from amp_pii_service.messages import rewrite_request, rewrite_response
from amp_pii_service.pseudonyms import PATTERN


def _collect(body: dict[str, Any], allow_unscanned_media: bool) -> list[str]:
    texts: list[str] = []

    def keep(text: str) -> str:
        texts.append(text)
        return text

    rewrite_request(body, keep, allow_unscanned_media=allow_unscanned_media)
    return texts


def _known_values_pattern(forward: Mapping[str, str]) -> re.Pattern[str] | None:
    if not forward:
        return None
    parts: list[str] = []
    for value in sorted(forward, key=len, reverse=True):
        before = r"(?<!\w)" if re.match(r"\w", value[0]) else ""
        after = r"(?!\w)" if re.match(r"\w", value[-1]) else ""
        parts.append(before + re.escape(value) + after)
    return re.compile("|".join(parts))


def _replace(
    text: str,
    findings: Sequence[Finding],
    forward: Mapping[str, str],
    known: re.Pattern[str] | None,
) -> str:
    existing = [match.span() for match in PATTERN.finditer(text)]
    pieces: list[str] = []
    position = 0
    for finding in findings:
        if any(finding.start < end and finding.end > start for start, end in existing):
            continue
        pieces.append(text[position : finding.start])
        pieces.append(forward[text[finding.start : finding.end]])
        position = finding.end
    pieces.append(text[position:])
    replaced = "".join(pieces)
    if known is None:
        return replaced
    # Second pass, outside pseudonyms only.
    segments = PATTERN.split(replaced)
    pseudonyms = [match.group(0) for match in PATTERN.finditer(replaced)]
    result: list[str] = []
    for index, segment in enumerate(segments[:: PATTERN.groups + 1]):
        result.append(known.sub(lambda match: forward[match.group(0)], segment))
        if index < len(pseudonyms):
            result.append(pseudonyms[index])
    return "".join(result)


async def pseudonymize_request(
    body: dict[str, Any],
    session: str,
    detector: Detector,
    store: MappingStore,
    *,
    allow_unscanned_media: bool = False,
) -> tuple[dict[str, Any], list[Finding]]:
    """The request with PII replaced by the session's pseudonyms, and what was detected.

    Raises :class:`amp_pii_service.messages.UnsupportedContentError` for content that cannot
    be scanned, unscanned media included unless ``allow_unscanned_media``.
    """
    texts = sorted(set(_collect(body, allow_unscanned_media)))

    def detect_all() -> dict[str, list[Finding]]:
        return {text: detector.detect(text) for text in texts}

    detected = await run_in_threadpool(detect_all)
    values = {
        text[f.start : f.end]: f.entity_type for text, found in detected.items() for f in found
    }
    forward = await store.pseudonymize(session, values)
    known = _known_values_pattern(forward)
    replaced = {text: _replace(text, detected[text], forward, known) for text in texts}
    findings = [finding for found in detected.values() for finding in found]
    rewritten = rewrite_request(
        body, lambda text: replaced[text], allow_unscanned_media=allow_unscanned_media
    )
    return rewritten, findings


async def reidentify_response(
    body: dict[str, Any], session: str, store: MappingStore
) -> dict[str, Any]:
    """The response with every pseudonym the session knows replaced by its value."""
    found: set[str] = set()

    def collect(text: str) -> str:
        found.update(match.group(0) for match in PATTERN.finditer(text))
        return text

    rewrite_response(body, collect)
    values = await store.reidentify(session, found)
    if not values:
        return body
    return rewrite_response(
        body, lambda text: PATTERN.sub(lambda m: values.get(m.group(0), m.group(0)), text)
    )
