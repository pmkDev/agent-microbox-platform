"""How the suite fails. Explicit raises, so ``python -O`` cannot turn a check off."""


class ConformanceError(AssertionError):
    """A hop chain, or the upstream itself, does not answer as a case requires."""


def require(condition: bool, message: str) -> None:
    """Raise :class:`ConformanceError` with ``message`` unless ``condition`` holds."""
    if not condition:
        raise ConformanceError(message)
