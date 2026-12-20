"""Deterministic token counts.

A token is a run of word characters or a single other non-space character, so
"Hello from the mock model." is 6 tokens. It is not a real tokenizer; it only has to be
stable, so that a request counts the same through any chain of hops.
"""

import json
import re
from typing import Any

from amp_mock_model._json import as_list, as_object

_TOKEN = re.compile(r"\w+|[^\w\s]")


def count_tokens(text: str) -> int:
    """Number of mock tokens in ``text``."""
    return len(_TOKEN.findall(text))


def _content_text(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    parts: list[str] = []
    for item in as_list(content):
        block = as_object(item)
        if block is None:
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "tool_use":
            parts.append(str(block.get("name", "")))
            parts.append(json.dumps(block.get("input", {}), sort_keys=True))
        elif kind == "tool_result":
            parts.extend(_content_text(block.get("content", "")))
        else:
            parts.append(json.dumps(block, sort_keys=True))
    return parts


def count_input_tokens(request: dict[str, Any]) -> int:
    """Input tokens of a Messages API request: system prompt, messages and tools."""
    parts = _content_text(request.get("system", ""))
    for item in as_list(request.get("messages")):
        message = as_object(item) or {}
        parts.extend(_content_text(message.get("content", "")))
    for tool in as_list(request.get("tools")):
        parts.append(json.dumps(tool, sort_keys=True))
    return sum(count_tokens(part) for part in parts)


def count_output_tokens(content: list[dict[str, Any]]) -> int:
    """Output tokens of the content blocks of a reply."""
    return sum(count_tokens(part) for part in _content_text(content))
