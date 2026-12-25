"""The lines of an event stream (server-sent events).

Only CR LF, LF and CR end one. ``str.splitlines()``, and with it httpx's ``aiter_lines()``,
also ends one at U+2028, U+2029, U+0085 and some more, which may stand unescaped in the JSON
an event carries: the event would be cut in two that nobody can read.
"""

import re
from collections.abc import AsyncIterator

_ENDING = re.compile("\r\n|\n|\r")


class LineSplitter:
    """Splits text that arrives in pieces. A line that has not ended yet waits."""

    def __init__(self) -> None:
        self._waiting = ""
        self._after_cr = False

    def feed(self, text: str) -> list[str]:
        """The lines that ``text`` ends, without their endings."""
        if self._after_cr and text:
            # The rest of a CR LF that was cut in two: the CR has ended its line already.
            text = text.removeprefix("\n")
            self._after_cr = False
        if not text:
            return []
        self._after_cr = text.endswith("\r")
        first, *more = _ENDING.split(text)
        if not more:
            self._waiting += first
            return []
        *lines, waiting = [self._waiting + first, *more]
        self._waiting = waiting
        return lines

    def rest(self) -> str:
        """What came after the last ending."""
        rest, self._waiting = self._waiting, ""
        return rest


async def lines_of(pieces: AsyncIterator[str]) -> AsyncIterator[str]:
    """The lines of a text that arrives in pieces, each as soon as it has ended."""
    splitter = LineSplitter()
    async for piece in pieces:
        for line in splitter.feed(piece):
            yield line
    rest = splitter.rest()
    if rest:
        yield rest
