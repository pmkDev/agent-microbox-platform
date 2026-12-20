"""The scenario workspace is the same repository wherever it is built."""

import base64
import re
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


# --- The live demo's copy ------------------------------------------------------------------

DEMO_BUNDLE_MODULE = (
    Path(__file__).resolve().parents[3]
    / "workers"
    / "sandbox"
    / "src"
    / "demo"
    / "scenario-workspace.ts"
)


def _committed_bundle() -> tuple[str, bytes]:
    text = DEMO_BUNDLE_MODULE.read_text(encoding="utf-8")
    commit = re.search(r'SCENARIO_BASE_COMMIT = "([0-9a-f]{40})"', text)
    encoded = re.search(r"SCENARIO_BUNDLE_BASE64 = `([A-Za-z0-9+/=\s]+)`", text)
    assert commit is not None, "the module's shape changed"
    assert encoded is not None, "the module's shape changed"
    return commit.group(1), base64.b64decode("".join(encoded.group(1).split()))


def test_the_live_demo_carries_the_scenario_workspace(tmp_path: Path) -> None:
    commit, bundle = _committed_bundle()
    assert commit == SCENARIO_BASE_COMMIT
    (tmp_path / "workspace.bundle").write_bytes(bundle)
    repo = tmp_path / "repo"
    git = ["git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "init", "--quiet", str(repo)], check=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [*git, "-C", str(repo), "fetch", "--quiet", str(tmp_path / "workspace.bundle"),
         "refs/amp/base:refs/amp/base"],
        check=True,
    )  # fmt: skip
    head = subprocess.run(  # noqa: S603
        [*git, "-C", str(repo), "rev-parse", "refs/amp/base"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert head.stdout.strip() == SCENARIO_BASE_COMMIT


def test_the_generator_writes_a_module_of_the_same_commit(tmp_path: Path) -> None:
    out = tmp_path / "scenario-workspace.ts"
    main(["--demo-bundle", str(out)])
    assert f'SCENARIO_BASE_COMMIT = "{SCENARIO_BASE_COMMIT}"' in out.read_text()
