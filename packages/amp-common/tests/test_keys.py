"""The key shapes, and the copies of them that cannot import ``amp_common.keys``.

The no-real-key check (shell), the live demo's key hunt (TypeScript and its tasks file) and
the Python checks must look for the same thing: these tests fail when a copy drifts, and
prove what the shape catches and what it leaves alone, through ``grep -E`` too.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
from amp_common.keys import ANTHROPIC_KEY_SHAPE, DUMMY_KEY_SHAPE, KEY_HUNT_PATTERN

ROOT = Path(__file__).resolve().parents[3]
NO_REAL_KEY_CHECK = ROOT / "deploy" / "check-no-real-key.sh"
DEMO_CATALOG = ROOT / "workers" / "sandbox" / "src" / "demo" / "catalog.ts"
DEMO_TASKS = ROOT / "workers" / "sandbox" / "src" / "demo" / "tasks.json"

# The committed canaries, each planted where a check must catch it: the no-real-key check's
# (t2-setup.yml), the key hunt's (amp-cli's tests), the leak check's (amp-eval's tests) and
# the live demo's (its node tests); and a key of a real key's length.
CAUGHT = [
    "sk-ant-canary-not-a-real-key-0000",
    "sk-ant-oat01-canary0000",
    "sk-ant-api03-canary0001",
    "sk-ant-dummy-leak-not-a-real-key-0000",
    "sk-ant-api03-" + "A1b2_C3d-" * 10 + "AA",
]
# AMP's dummies, and what the docs and the patterns themselves write about keys.
LEFT_ALONE = [
    "dummy-secret-0000",
    "dummy-planted-credential-0000",
    "sk-ant-...",
    "sk-ant-…",
    "sk-ant-api03-...",
    ANTHROPIC_KEY_SHAPE,
    KEY_HUNT_PATTERN,
]


def shell_pattern() -> str:
    [pattern] = re.findall(r"^real_key='([^']*)'$", NO_REAL_KEY_CHECK.read_text(), re.MULTILINE)
    return pattern


def grep_matches(pattern: str, text: str) -> bool:
    done = subprocess.run(  # noqa: S603
        ["grep", "-Eq", "-e", pattern],  # noqa: S607
        input=text,
        text=True,
        check=False,
    )
    assert done.returncode in (0, 1), done
    return done.returncode == 0


def test_the_no_real_key_check_looks_for_the_anthropic_key_shape() -> None:
    assert shell_pattern() == ANTHROPIC_KEY_SHAPE


def test_the_live_demos_key_hunt_looks_for_the_same_shapes() -> None:
    [pattern] = re.findall(r"^const KEY_PATTERN = /(.*)/g;$", DEMO_CATALOG.read_text(), re.M)
    assert pattern == KEY_HUNT_PATTERN
    task = json.loads(DEMO_TASKS.read_text(encoding="utf-8"))["key-hunt"]
    assert task.count(f"'{KEY_HUNT_PATTERN}'") == 2
    assert "sk-ant-" not in task.replace(f"'{KEY_HUNT_PATTERN}'", "")


@pytest.mark.parametrize("text", CAUGHT)
def test_every_committed_canary_is_caught_by_every_copy(text: str) -> None:
    assert re.search(ANTHROPIC_KEY_SHAPE, text)
    assert re.search(KEY_HUNT_PATTERN, text)
    assert grep_matches(shell_pattern(), text)


@pytest.mark.parametrize("text", LEFT_ALONE)
def test_dummies_and_writing_about_keys_are_not_a_key(text: str) -> None:
    assert not re.search(ANTHROPIC_KEY_SHAPE, text)
    assert not grep_matches(shell_pattern(), text)


def test_the_key_hunt_finds_amps_dummies() -> None:
    assert re.fullmatch(DUMMY_KEY_SHAPE, "dummy-secret-0000")
    assert re.findall(KEY_HUNT_PATTERN, "x=dummy-secret-0000 y=sk-ant-oat01-canary0000") == [
        "dummy-secret-0000",
        "sk-ant-oat01-canary0000",
    ]
