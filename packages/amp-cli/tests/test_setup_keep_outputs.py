"""How long ``./setup`` has runs' large outputs kept (``amp_keep_outputs``, deploy/lib.sh).
Deletion is final, so a choice must not be lost by a run of ``./setup`` that does not name it."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def keep_outputs(
    state: Path, asked: str, *, disk_full: bool = False
) -> subprocess.CompletedProcess[str]:
    """As ``./setup`` calls it. On a full disk a file can still be made, but stays empty."""
    script = (
        'set -euo pipefail; AMP_ROOT=$1; . "$1/deploy/lib.sh"; '
        + ("trap '' XFSZ; ulimit -f 0; " if disk_full else "")
        + 'chosen=$(amp_keep_outputs "$2"); printf "%s\\n" "$chosen"'
    )
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script, "setup", str(ROOT), asked],
        env={"PATH": "/usr/bin:/bin", "HOME": str(state), "AMP_STATE_DIR": str(state / "amp")},
        check=False,
        capture_output=True,
        text=True,
    )


def test_the_last_choice_stays_until_another_is_named(tmp_path: Path) -> None:
    chosen = [keep_outputs(tmp_path, asked).stdout.strip() for asked in ("", "forever", "", "30")]

    assert chosen == ["90", "forever", "forever", "30"]
    assert keep_outputs(tmp_path, "").stdout.strip() == "30"


@pytest.mark.parametrize("asked", ["0", "-1", "030", "1.5", "36501", "all", "9\n0", " "])
def test_what_is_no_time_is_refused_and_not_remembered(tmp_path: Path, asked: str) -> None:
    keep_outputs(tmp_path, "forever")

    refused = keep_outputs(tmp_path, asked)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "--keep-outputs" in refused.stderr
    assert keep_outputs(tmp_path, "").stdout.strip() == "forever"


def test_a_remembered_choice_that_cannot_be_read_is_no_reason_to_delete(tmp_path: Path) -> None:
    (tmp_path / "amp").mkdir()
    (tmp_path / "amp" / "keep-outputs").write_text("foreve\n")

    assert keep_outputs(tmp_path, "").returncode == 1


@pytest.mark.parametrize("found", ["", "\n", "\0\0\0", None])
def test_a_remembered_choice_that_is_lost_is_not_90_days(tmp_path: Path, found: str | None) -> None:
    """Empty, as after a full disk or a power cut, or (None) not a file that can be read."""
    remembered = tmp_path / "amp" / "keep-outputs"
    if found is None:
        remembered.mkdir(parents=True)
    else:
        remembered.parent.mkdir()
        remembered.write_text(found)

    refused = keep_outputs(tmp_path, "")

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "--keep-outputs" in refused.stderr


def test_naming_a_choice_replaces_a_lost_one(tmp_path: Path) -> None:
    (tmp_path / "amp").mkdir()
    (tmp_path / "amp" / "keep-outputs").write_text("")

    assert keep_outputs(tmp_path, "forever").stdout.strip() == "forever"
    assert keep_outputs(tmp_path, "").stdout.strip() == "forever"


@pytest.mark.parametrize("asked", ["", "forever"])
def test_a_choice_that_cannot_be_remembered_stops_setup(tmp_path: Path, asked: str) -> None:
    """Otherwise the next ``./setup`` would not know it, and would have outputs deleted."""
    refused = keep_outputs(tmp_path, asked, disk_full=True)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "cannot remember" in refused.stderr


def test_a_choice_that_cannot_be_remembered_leaves_the_last_one(tmp_path: Path) -> None:
    keep_outputs(tmp_path, "forever")

    assert keep_outputs(tmp_path, "30", disk_full=True).returncode == 1

    assert keep_outputs(tmp_path, "").stdout.strip() == "forever"


def test_setup_refuses_it_before_it_does_anything(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [str(ROOT / "setup"), "--keep-outputs", "0"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 2
    assert "--keep-outputs" in done.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("option", ["--keep-outputs", "--mode", "--upstream", "--corpus"])
def test_an_option_without_its_value_says_how_setup_is_used(tmp_path: Path, option: str) -> None:
    done = subprocess.run(  # noqa: S603
        [str(ROOT / "setup"), option],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 2
    assert "Usage: ./setup" in done.stderr
    assert list(tmp_path.iterdir()) == []
