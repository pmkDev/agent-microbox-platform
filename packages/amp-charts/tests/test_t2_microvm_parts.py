"""The parts of ``microvm-backend-run`` (ticket #142): the microVM backend's T2 tests run on
several runners at once, and each test runs in exactly one of them."""

import importlib
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

ROOT = Path(__file__).resolve().parents[3]
MODULE = "packages/amp-sandbox/tests/t2_microvm_backend.py"
OWN_REPOSITORY = "test_amps_own_repository_is_handed_over_whole_and_nothing_else_is_in_the_box"


def _run() -> dict[str, Any]:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/t2-microvm-backend.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]["microvm-backend-run"]


def _parts() -> dict[str, str]:
    return {part["part"]: part["tests"] for part in _run()["strategy"]["matrix"]["include"]}


def _collected(tests: str = "") -> list[str]:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "--collect-only", "--quiet", "-k", tests, MODULE],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if line.startswith(MODULE)]


@pytest.fixture(scope="module")
def tests_of_parts() -> dict[str, list[str]]:
    parts = _parts()
    with ThreadPoolExecutor() as threads:
        found = threads.map(_collected, parts.values())
        return dict(zip(parts, found, strict=True))


def test_every_t2_test_runs_in_exactly_one_part(tests_of_parts: dict[str, list[str]]) -> None:
    everything = _collected()

    assert everything
    assert Counter(test for part in tests_of_parts.values() for test in part) == Counter(everything)


def test_the_longest_test_has_a_part_of_its_own(tests_of_parts: dict[str, list[str]]) -> None:
    [test] = tests_of_parts["own-repository"]

    assert test.endswith(f"::{OWN_REPOSITORY}")


def test_the_tests_of_a_part_are_those_its_job_runs() -> None:
    [step] = [step for step in _run()["steps"] if MODULE in step.get("run", "")]

    assert step["env"] == {"TESTS": "${{ matrix.tests }}"}
    assert '-k "$TESTS"' in step["run"]


def test_what_one_part_is_enough_for_runs_in_a_part_there_is() -> None:
    conditions = [
        step["if"].removeprefix("matrix.part == ").strip("'")
        for step in _run()["steps"]
        if "matrix.part" in step.get("if", "")
    ]

    assert conditions
    assert set(conditions) <= set(_parts())
