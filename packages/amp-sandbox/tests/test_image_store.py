"""Filling the image store (ADR-0022) with a stand-in for ``microbox fetch``. That a changed
entry never boots is microbox's doing, and T2 shows it."""

import json
import sys
from pathlib import Path

import pytest
from amp_sandbox.image_store import StoreError, fill

BASE = "sha256-" + "a" * 64
PYTHON = "sha256-" + "b" * 64
OLD = "sha256-" + "c" * 64

#: Stores what is asked for, after failing as often as the file ``failures`` says.
_MICROBOX = f"""\
#!{sys.executable}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
args = sys.argv[1:]
with (here / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
failures = here / "failures"
if failures.exists() and int(failures.read_text()):
    failures.write_text(str(int(failures.read_text()) - 1))
    sys.exit(9)
store = pathlib.Path(args[args.index("--store") + 1])
digests = {{"microbox-base": "{"a" * 64}", "python@3.13.18": "{"b" * 64}"}}
stored = []
for i, arg in enumerate(args):
    if arg in ("--image", "--toolchain"):
        name = args[i + 1]
        (store / ("sha256-" + digests[name])).mkdir(exist_ok=True)
        stored.append({{"name": name, "image": "ghcr.io/x/y@sha256:" + digests[name],
                        "result": "new"}})
print(json.dumps({{"schema_version": 1, "stored": stored}}))
"""


@pytest.fixture
def microbox(tmp_path: Path) -> Path:
    program = tmp_path / "bin" / "microbox"
    program.parent.mkdir()
    program.write_text(_MICROBOX)
    program.chmod(0o755)
    return program


@pytest.fixture
def store(tmp_path: Path) -> Path:
    directory = tmp_path / "store"
    (directory / OLD / "blobs").mkdir(parents=True)
    (directory / ".partial").mkdir()
    return directory


def calls(microbox: Path) -> list[list[str]]:
    return [json.loads(line) for line in (microbox.parent / "calls").read_text().splitlines()]


def fill_both(store: Path, microbox: Path) -> None:
    fill(store, ["microbox-base"], ["python@3.13.18"], microbox=str(microbox), pause_s=0)


def test_the_store_holds_what_was_asked_for_and_nothing_else(store: Path, microbox: Path) -> None:
    fill_both(store, microbox)

    assert calls(microbox) == [
        ["fetch", "--store", str(store), "--json", "--image", "microbox-base",
         "--toolchain", "python@3.13.18"]
    ]  # fmt: skip
    assert sorted(entry.name for entry in store.iterdir()) == [".partial", BASE, PYTHON]


def test_a_download_that_breaks_off_is_tried_again(store: Path, microbox: Path) -> None:
    (microbox.parent / "failures").write_text("2")

    fill_both(store, microbox)

    assert len(calls(microbox)) == 3
    assert (store / BASE).is_dir()


def test_a_store_that_cannot_be_filled_keeps_what_it_has(store: Path, microbox: Path) -> None:
    (microbox.parent / "failures").write_text("3")

    with pytest.raises(StoreError, match="exited 9 3 times"):
        fill_both(store, microbox)

    # An installation that was there before keeps working.
    assert (store / OLD).is_dir()
