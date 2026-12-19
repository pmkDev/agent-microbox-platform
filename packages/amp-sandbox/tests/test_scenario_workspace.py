"""The scenario workspace is the same repository wherever it is built."""

import subprocess
from pathlib import Path

import pytest
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, build, main


def test_the_workspace_has_the_pinned_commit(tmp_path: Path) -> None:
    assert build(tmp_path / "workspace") == SCENARIO_BASE_COMMIT


def test_the_coding_task_starts_from_a_failing_test(tmp_path: Path) -> None:
    build(tmp_path / "workspace")
    text = (tmp_path / "workspace" / "text.py").read_text()
    assert "def slugify" not in text
    assert "slugify" in (tmp_path / "workspace" / "test_text.py").read_text()


def test_the_command_refuses_a_directory_that_is_not_empty(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    with pytest.raises(ValueError, match="not empty"):
        main([str(tmp_path)])


def test_the_command_prints_the_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main([str(tmp_path / "workspace")])
    assert capsys.readouterr().out.strip() == SCENARIO_BASE_COMMIT
    log = subprocess.run(
        ["git", "log", "--format=%H"],  # noqa: S607
        cwd=tmp_path / "workspace",
        capture_output=True,
        text=True,
        check=True,
    )
    assert log.stdout.split() == [SCENARIO_BASE_COMMIT]
