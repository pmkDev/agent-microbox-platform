"""Scripted replies and how a request selects one.

A fixture names the content of a last user message (``when``) and either the content
blocks of the reply or a scripted error. A request selects the fixture whose ``when`` has
the same fingerprint as the request's last user message. The fingerprint ignores the
difference between a string and a list of text blocks, and ``cache_control`` markers.

A last user message that is plain text with pseudonyms in it (``[[PERSON_k7m2qx]]``, as
the PII service writes them) also selects the text fixture it equals once every
pseudonym stands for some words (:func:`match_pseudonymized`). Which words the PII
service replaces depends on its detector and the session; the mock's reply does not.
"""

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from importlib import resources
from typing import Any

from amp_mock_model._json import as_list, as_object


@dataclass(frozen=True)
class ScriptedError:
    """An error response in Anthropic's error shape."""

    status: int
    type: str
    message: str
    retry_after: int | None = None


@dataclass(frozen=True)
class Fixture:
    """A scripted reply (``content``) or error (``error``) for one last user message."""

    when: str | list[dict[str, Any]]
    content: list[dict[str, Any]] | None = None
    error: ScriptedError | None = None
    name: str = ""

    def __post_init__(self) -> None:
        if (self.content is None) == (self.error is None):
            raise ValueError(f"fixture {self.name!r} needs exactly one of content and error")


def _canonical_content(content: Any) -> list[Any]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    blocks: list[Any] = []
    for item in as_list(content):
        block = as_object(item)
        if block is None:
            blocks.append(item)
        elif block.get("type") == "text":
            blocks.append({"type": "text", "text": block.get("text")})
        elif block.get("type") == "tool_result":
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.get("tool_use_id"),
                    "content": _canonical_content(block.get("content", "")),
                    "is_error": bool(block.get("is_error", False)),
                }
            )
        else:
            blocks.append({key: value for key, value in block.items() if key != "cache_control"})
    return blocks


def fingerprint(content: Any) -> str:
    """Stable fingerprint of the content of a user message."""
    canonical = json.dumps(_canonical_content(content), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def fixtures_from_json(entries: list[Any]) -> list[Fixture]:
    """Fixtures from their JSON form (the format of the packaged ``fixtures.json``)."""
    fixtures: list[Fixture] = []
    for item in entries:
        entry = as_object(item) or {}
        error = as_object(entry.get("error"))
        fixtures.append(
            Fixture(
                name=str(entry.get("name", "")),
                when=entry["when"],
                content=entry.get("content"),
                error=ScriptedError(
                    status=int(error["status"]),
                    type=str(error["type"]),
                    message=str(error["message"]),
                    retry_after=error.get("retry_after"),
                )
                if error is not None
                else None,
            )
        )
    return fixtures


#: The packaged script: the conformance replies, then the RAG eval's replies (written by
#: ``amp eval rag --write-mock-fixtures`` from the eval dataset in ``amp-eval``).
SCRIPT_FILES = ("fixtures.json", "rag-fixtures.json")


def default_fixtures() -> list[Fixture]:
    """The packaged script. Every reply in it is invented."""
    package = resources.files("amp_mock_model")
    fixtures: list[Fixture] = []
    for name in SCRIPT_FILES:
        fixtures.extend(fixtures_from_json(json.loads(package.joinpath(name).read_text())))
    return fixtures


#: A pseudonym as the PII service writes it: ``[[<ENTITY_TYPE>_<6 character tag>]]``.
PSEUDONYM = re.compile(r"\[\[[A-Z][A-Z_]{0,31}_[23456789abcdefghjkmnpqrstuvwxyz]{6}\]\]")


def _plain_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    blocks = _canonical_content(content)
    if len(blocks) == 1 and isinstance(blocks[0], dict):
        block: dict[str, Any] = blocks[0]  # pyright: ignore[reportUnknownVariableType]
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            return block["text"]
    return None


def match_pseudonymized(content: Any, fixtures: Iterable[Fixture]) -> Fixture | None:
    """The first text fixture that ``content`` equals with each pseudonym read as words."""
    text = _plain_text(content)
    if text is None or PSEUDONYM.search(text) is None:
        return None
    literal = [re.escape(part) for part in PSEUDONYM.split(text)]
    pattern = re.compile(r"\S.*?".join(literal), re.DOTALL)
    for fixture in fixtures:
        when = _plain_text(fixture.when)
        if when is not None and pattern.fullmatch(when) is not None:
            return fixture
    return None
