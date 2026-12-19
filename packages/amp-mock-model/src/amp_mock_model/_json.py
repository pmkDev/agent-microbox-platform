"""Typed views of decoded JSON values."""

from typing import Any, cast


def as_object(value: Any) -> dict[str, Any] | None:
    """``value`` as a JSON object, or None when it is not one."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def as_list(value: Any) -> list[Any]:
    """``value`` as a JSON array, or an empty list when it is not one."""
    return cast(list[Any], value) if isinstance(value, list) else []
