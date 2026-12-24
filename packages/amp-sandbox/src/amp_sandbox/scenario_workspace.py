"""The scenario workspace: the small repository the sandbox scenarios run against.

Built byte for byte the same everywhere (fixed content, author and dates), so its commit
id is a constant: the sandbox service image builds it at ``/opt/amp/scenario-workspace``
and ``amp run <scenario>`` names :data:`SCENARIO_BASE_COMMIT` without asking anyone.

    python -m amp_sandbox.scenario_workspace <directory>

The live demo's Worker has no sandbox service to hand it the workspace, so it carries the
git bundle itself (``workers/sandbox/src/demo/scenario-workspace.ts``), written by

    python -m amp_sandbox.scenario_workspace --demo-bundle <file>
"""

import base64
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from amp_sandbox.workspace import bundle_start_commit

#: Where the sandbox service image holds the workspace.
SCENARIO_WORKSPACE = "file:///opt/amp/scenario-workspace"
#: Its only commit. ``tests/test_scenario_workspace.py`` rebuilds it and checks this.
SCENARIO_BASE_COMMIT = "30e65ce43cc44d196627f55174470980fe94634f"

#: The coding task's starting point: ``slugify`` is missing, its test is there.
FILES = {
    "README.md": "# Scenario workspace\n\nThe repository AMP's sandbox scenarios run against.\n",
    "text.py": (
        '"""Small text helpers."""\n'
        "\n"
        "\n"
        "def words(text: str) -> list[str]:\n"
        "    return text.split()\n"
    ),
    "test_text.py": (
        "from text import slugify, words\n"
        "\n"
        "\n"
        "def test_words() -> None:\n"
        '    assert words("a b") == ["a", "b"]\n'
        "\n"
        "\n"
        "def test_slugify() -> None:\n"
        '    assert slugify("Hello, World!") == "hello-world"\n'
    ),
}

_IDENTITY = {
    "GIT_AUTHOR_NAME": "AMP",
    "GIT_AUTHOR_EMAIL": "amp@example.invalid",
    "GIT_AUTHOR_DATE": "2026-12-19T00:00:00Z",
    "GIT_COMMITTER_NAME": "AMP",
    "GIT_COMMITTER_EMAIL": "amp@example.invalid",
    "GIT_COMMITTER_DATE": "2026-12-19T00:00:00Z",
}


def build(directory: Path) -> str:
    """Create the workspace in the empty or missing ``directory``; return its commit id."""
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError(f"{directory} is not empty")
    for name, content in FILES.items():
        (directory / name).write_text(content, encoding="utf-8")
    _git(directory, "init", "--quiet", "--initial-branch=main")
    _git(directory, "add", "--", *sorted(FILES))
    _git(directory, "commit", "--quiet", "--no-gpg-sign", "-m", "Scenario workspace")
    return _git(directory, "rev-parse", "HEAD").strip()


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed git arguments
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(cwd)}
        | _IDENTITY,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def demo_bundle_module() -> str:
    """The TypeScript module holding the workspace as a base64 git bundle (refs/amp/base)."""
    with tempfile.TemporaryDirectory(prefix="amp-scenario-") as scratch:
        directory = Path(scratch) / "workspace"
        commit = build(directory)
        file = Path(scratch) / "workspace.bundle"
        bundle_start_commit(directory / ".git" / "objects", commit, file)
        bundle = file.read_bytes()
    encoded = "\n".join(
        textwrap.wrap(base64.b64encode(bundle).decode("ascii"), 100, break_on_hyphens=False)
    )
    return (
        "// The scenario workspace as a git bundle holding its commit as refs/amp/base: what the\n"
        "// live demo hands a sandbox at start, where lite mode's sandbox service sends one.\n"
        "// Generated; do not edit. `uv run python -m amp_sandbox.scenario_workspace\n"
        "// --demo-bundle workers/sandbox/src/demo/scenario-workspace.ts` writes it, and\n"
        "// packages/amp-sandbox/tests/test_scenario_workspace.py checks it.\n\n"
        f'export const SCENARIO_BASE_COMMIT = "{commit}";\n\n'
        f'export const SCENARIO_BUNDLE_BASE64 = `\n{encoded}\n`.replace(/\\s+/g, "");\n'
    )


USAGE = (
    "usage: python -m amp_sandbox.scenario_workspace <directory>\n"
    "       python -m amp_sandbox.scenario_workspace --demo-bundle <file>"
)


def main(argv: list[str] | None = None) -> None:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) == 2 and arguments[0] == "--demo-bundle":
        Path(arguments[1]).write_text(demo_bundle_module(), encoding="utf-8")
        return
    if len(arguments) != 1:
        raise SystemExit(USAGE)
    commit = build(Path(arguments[0]))
    if commit != SCENARIO_BASE_COMMIT:
        raise SystemExit(f"built {commit}, expected {SCENARIO_BASE_COMMIT}")
    print(commit)


if __name__ == "__main__":
    main()
