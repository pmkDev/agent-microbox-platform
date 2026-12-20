"""A GitHub Actions expression evaluator for the workflow tests (``tests/test_*_workflow.py``).

It evaluates what the workflows' job conditions use: context paths, string literals,
``==``, ``!=``, ``!``, ``&&``, ``||`` and parentheses. A path the test's context does not
model fails the test, so a condition never passes by reading a context the test forgot.
Functions (``always()``, ``hashFiles()``) are not supported.
"""

import re
from dataclasses import dataclass

_TOKEN = re.compile(r"\s*(?:(\|\||&&|==|!=|!|\(|\))|'([^']*)'|([A-Za-z_][\w.-]*))")


@dataclass
class _Parser:
    tokens: list[tuple[str, str]]
    context: dict[str, str]
    at: int = 0

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.at] if self.at < len(self.tokens) else None

    def _take(self, operator: str) -> bool:
        if self._peek() == ("op", operator):
            self.at += 1
            return True
        return False

    def expression(self) -> object:
        left = self._conjunction()
        while self._take("||"):
            right = self._conjunction()
            left = left or right
        return left

    def _conjunction(self) -> object:
        left = self._comparison()
        while self._take("&&"):
            right = self._comparison()
            left = left and right
        return left

    def _comparison(self) -> object:
        left = self._unary()
        if self._take("=="):
            return left == self._unary()
        if self._take("!="):
            return left != self._unary()
        return left

    def _unary(self) -> object:
        if self._take("!"):
            return not self._unary()
        if self._take("("):
            value = self.expression()
            assert self._take(")"), "unbalanced parentheses"
            return value
        token = self._peek()
        assert token is not None, "expression ends early"
        self.at += 1
        kind, text = token
        if kind == "str":
            return text
        assert kind == "path", f"unexpected {text!r}"
        assert text in self.context, f"context {text!r} is not modelled by this test"
        return self.context[text]


def evaluate(condition: str, context: dict[str, str]) -> bool:
    """Whether ``condition`` holds in ``context`` (context path -> value)."""
    tokens: list[tuple[str, str]] = []
    position = 0
    condition = condition.strip()
    while position < len(condition):
        found = _TOKEN.match(condition, position)
        assert found is not None, f"cannot read {condition[position:]!r}"
        operator, string, path = found.groups()
        if operator is not None:
            tokens.append(("op", operator))
        elif string is not None:
            tokens.append(("str", string))
        else:
            tokens.append(("path", path))
        position = found.end()
    parser = _Parser(tokens, context)
    value = parser.expression()
    assert parser.at == len(tokens), f"trailing tokens in {condition!r}"
    return bool(value)
