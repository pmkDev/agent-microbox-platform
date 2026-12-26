"""What every test run of this repository has."""

from typing import cast

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--leave-out",
        action="append",
        default=[],
        metavar="NAME",
        help="leave out the tests that use the fixture NAME or have NAME as a parameter;"
        " repeatable (.amp.toml says what a box cannot run)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    names = set(cast(list[str], config.getoption("leave_out")))
    kept: list[pytest.Item] = []
    left: list[pytest.Item] = []
    for item in items:
        # `fixturenames` holds the fixtures behind other fixtures too.
        used: list[object] = list(getattr(item, "fixturenames", ()))
        if callspec := getattr(item, "callspec", None):
            used += callspec.params.values()
        (left if any(name in used for name in names) else kept).append(item)
    if left:
        config.hook.pytest_deselected(items=left)
        items[:] = kept
