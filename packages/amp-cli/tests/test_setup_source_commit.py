"""The commit ``./setup`` names as AMP's configuration (``amp_source_commit``, deploy/lib.sh),
which every run records in its factory state."""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def git(cwd: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    done = subprocess.run(  # noqa: S603
        ["git", "-c", "core.hooksPath=/dev/null", *identity, *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def named(checkout: Path) -> str:
    script = 'set -euo pipefail; AMP_ROOT=$1; . "$AMP_ROOT/deploy/lib.sh"; amp_source_commit'
    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script, "setup", str(checkout)],
        env={"PATH": "/usr/bin:/bin", "HOME": str(checkout)},
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def checkout(tmp_path: Path) -> Path:
    directory = tmp_path / "amp"
    (directory / "deploy").mkdir(parents=True)
    (directory / "docs").mkdir()
    for name in ("lib.sh", "pins.env"):
        shutil.copy(ROOT / "deploy" / name, directory / "deploy" / name)
    return directory


def test_it_is_the_commit_that_the_checkout_is_at(tmp_path: Path) -> None:
    directory = checkout(tmp_path)
    git(directory, "init", "--quiet")
    git(directory, "add", "--all")
    git(directory, "commit", "-qm", "base")

    assert named(directory) == git(directory, "rev-parse", "HEAD")


def test_a_change_to_what_is_installed_is_said(tmp_path: Path) -> None:
    directory = checkout(tmp_path)
    git(directory, "init", "--quiet")
    git(directory, "add", "--all")
    git(directory, "commit", "-qm", "base")
    head = git(directory, "rev-parse", "HEAD")

    # ./setup records evidence there, which nothing is installed from.
    (directory / "docs" / "evidence.json").write_text("{}")
    assert named(directory) == head

    (directory / "deploy" / "new.yaml").write_text("a: 1\n")
    assert named(directory) == f"{head}+changes"


def test_without_a_git_checkout_there_is_none(tmp_path: Path) -> None:
    assert named(checkout(tmp_path)) == ""
