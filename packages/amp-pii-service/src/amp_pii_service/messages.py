"""Where text lives in Messages API requests and responses, and how it is rewritten.

Requests: the system prompt, every message's text blocks, tool results (string or text
blocks), tool-call inputs (every string, at any depth) and documents with a text source.
Thinking blocks pass unchanged both ways: they are model output being replayed, and the
API verifies their signature. Media the service cannot scan (image blocks, there is no
OCR, and documents without a plain text source) is refused unless the caller of
:func:`rewrite_request` explicitly allows it to pass unscanned. Any other content block
is refused: what the service cannot scan does not reach the model.

Responses: text blocks, tool-call inputs, and an error's message.
"""

from collections.abc import Callable
from typing import Any, cast

Rewrite = Callable[[str], str]

_UNCHANGED_BLOCKS = frozenset({"thinking", "redacted_thinking"})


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


def _unscanned_media(block: dict[str, Any], allow: bool, where: str, what: str) -> Any:
    if allow:
        return block
    raise UnsupportedContentError(
        f"{where}: the PII service cannot scan {what} for personal data and refuses it"
    )


def _block(block: Any, rewrite: Rewrite, where: str, allow_media: bool) -> Any:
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
        return {**block, "content": _content(content, rewrite, f"{where}.content", allow_media)}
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
        return _unscanned_media(block, allow_media, where, "a document without a plain text source")
    if kind == "image":
        return _unscanned_media(block, allow_media, where, "an image")
    if kind in _UNCHANGED_BLOCKS:
        return block
    raise UnsupportedContentError(
        f"{where}: the PII service does not accept {kind!r} content blocks"
    )


def _content(content: Any, rewrite: Rewrite, where: str, allow_media: bool) -> Any:
    if isinstance(content, str):
        return rewrite(content)
    if isinstance(content, list):
        return [
            _block(block, rewrite, f"{where}.{index}", allow_media)
            for index, block in enumerate(cast(list[Any], content))
        ]
    return content


def rewrite_request(
    body: dict[str, Any], rewrite: Rewrite, *, allow_unscanned_media: bool = False
) -> dict[str, Any]:
    """``body`` with every text that may carry PII replaced by ``rewrite(text)``.

    Raises :class:`UnsupportedContentError` for content the service cannot scan; with
    ``allow_unscanned_media``, images and documents without a text source pass unchanged
    instead. Fields it does not know (``model``, ``tools``, ``metadata``, ...) are kept as
    they are.
    """
    result = dict(body)
    if "system" in body:
        result["system"] = _content(body["system"], rewrite, "system", allow_unscanned_media)
    messages = body.get("messages")
    if isinstance(messages, list):
        rewritten: list[Any] = []
        for index, message in enumerate(cast(list[Any], messages)):
            if isinstance(message, dict) and "content" in message:
                message = cast(dict[str, Any], message)
                message = {
                    **message,
                    "content": _content(
                        message["content"],
                        rewrite,
                        f"messages.{index}.content",
                        allow_unscanned_media,
                    ),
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
