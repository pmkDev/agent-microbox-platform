"""Where text lives in Messages API requests and responses, and how it is rewritten.

Requests: the system prompt, every message's text blocks, tool results (string or text
blocks), tool-call inputs (every string, at any depth) and documents with a text source.
Image blocks pass unscanned (there is no OCR). Thinking blocks pass unchanged both ways,
because the API verifies their signature. Any other content block, and a document that
is not plain text, is refused: what the service cannot scan does not reach the model.

Responses: text blocks, tool-call inputs, and an error's message.
"""

from collections.abc import Callable
from typing import Any, cast

Rewrite = Callable[[str], str]

_UNCHANGED_BLOCKS = frozenset({"image", "thinking", "redacted_thinking"})


class UnsupportedContentError(ValueError):
    """The request holds content the PII service cannot scan."""


def _strings(value: Any, rewrite: Rewrite) -> Any:
    """Every string in a JSON value rewritten (object keys stay as they are)."""
    if isinstance(value, str):
        return rewrite(value)
    if isinstance(value, list):
        return [_strings(item, rewrite) for item in cast(list[Any], value)]
    if isinstance(value, dict):
        return {key: _strings(item, rewrite) for key, item in cast(dict[str, Any], value).items()}
    return value


def _block(block: Any, rewrite: Rewrite, where: str) -> Any:
    if not isinstance(block, dict):
        raise UnsupportedContentError(f"{where}: a content block must be an object")
    block = cast(dict[str, Any], block)
    kind = block.get("type")
    if kind == "text":
        return {**block, "text": _strings(block.get("text"), rewrite)}
    if kind == "tool_use":
        return {**block, "input": _strings(block.get("input"), rewrite)}
    if kind == "tool_result":
        content = block.get("content")
        if content is None:
            return block
        return {**block, "content": _content(content, rewrite, f"{where}.content")}
    if kind == "document":
        source = block.get("source")
        if isinstance(source, dict) and cast(dict[str, Any], source).get("type") == "text":
            source = cast(dict[str, Any], source)
            return {
                **block,
                "source": {**source, "data": _strings(source.get("data"), rewrite)},
                **(
                    {"title": rewrite(block["title"])}
                    if isinstance(block.get("title"), str)
                    else {}
                ),
                **(
                    {"context": rewrite(block["context"])}
                    if isinstance(block.get("context"), str)
                    else {}
                ),
            }
        raise UnsupportedContentError(
            f"{where}: the PII service only accepts documents with a plain text source"
        )
    if kind in _UNCHANGED_BLOCKS:
        return block
    raise UnsupportedContentError(
        f"{where}: the PII service does not accept {kind!r} content blocks"
    )


def _content(content: Any, rewrite: Rewrite, where: str) -> Any:
    if isinstance(content, str):
        return rewrite(content)
    if isinstance(content, list):
        return [
            _block(block, rewrite, f"{where}.{index}")
            for index, block in enumerate(cast(list[Any], content))
        ]
    return content


def rewrite_request(body: dict[str, Any], rewrite: Rewrite) -> dict[str, Any]:
    """``body`` with every text that may carry PII replaced by ``rewrite(text)``.

    Raises :class:`UnsupportedContentError` for content the service cannot scan. Fields it
    does not know (``model``, ``tools``, ``metadata``, ...) are kept as they are.
    """
    result = dict(body)
    if "system" in body:
        result["system"] = _content(body["system"], rewrite, "system")
    messages = body.get("messages")
    if isinstance(messages, list):
        rewritten: list[Any] = []
        for index, message in enumerate(cast(list[Any], messages)):
            if isinstance(message, dict) and "content" in message:
                message = cast(dict[str, Any], message)
                message = {
                    **message,
                    "content": _content(message["content"], rewrite, f"messages.{index}.content"),
                }
            rewritten.append(message)
        result["messages"] = rewritten
    return result


def rewrite_response(body: dict[str, Any], rewrite: Rewrite) -> dict[str, Any]:
    """A message or an error body with its text blocks, tool inputs and message rewritten."""
    result = dict(body)
    content = body.get("content")
    if isinstance(content, list):
        blocks: list[Any] = []
        for block in cast(list[Any], content):
            if isinstance(block, dict):
                block = cast(dict[str, Any], block)
                if block.get("type") == "text":
                    block = {**block, "text": _strings(block.get("text"), rewrite)}
                elif block.get("type") == "tool_use":
                    block = {**block, "input": _strings(block.get("input"), rewrite)}
            blocks.append(block)
        result["content"] = blocks
    error = body.get("error")
    if isinstance(error, dict) and isinstance(cast(dict[str, Any], error).get("message"), str):
        error = cast(dict[str, Any], error)
        result["error"] = {**error, "message": rewrite(error["message"])}
    return result
