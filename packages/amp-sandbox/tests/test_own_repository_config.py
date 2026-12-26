"""AMP's own repository config, ``.amp.toml`` (docs/own-repository.md): AMP can be handed to AMP.

What the box is like is not something a test can show: it has no model, no network and no Docker.
These tests keep the file and its selection of tests valid, so that a change to the repository
cannot leave them behind unnoticed.
"""

import json
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

from amp_sandbox.lockfiles import MAX_LOCKFILES_BYTES, locked_packages
from amp_sandbox.repository_config import (
    CONFIG_NAME,
    LOCKFILES,
    RepositoryConfig,
    check_limits,
    parse_repository_config,
)

REPOSITORY = Path(__file__).resolve().parents[3]
#: The highest limits of the platform as ./setup deploys it (docs/repository-config.md).
HIGHEST = {"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408}
#: Where a lockfile is nobody's own: what was installed or built.
_NOT_OWN = {".venv", "node_modules", "target", "local"}


def own_config() -> RepositoryConfig:
    return parse_repository_config((REPOSITORY / CONFIG_NAME).read_text(encoding="utf-8"))


def lockfiles_of(directory: Path) -> Iterator[str]:
    for path, directories, files in directory.walk():
        directories[:] = [name for name in directories if name not in _NOT_OWN]
        yield from (
            (path / name).relative_to(directory).as_posix() for name in files if name in LOCKFILES
        )


def test_amp_reads_its_own_config_and_has_its_limits_to_give() -> None:
    config = own_config()

    check_limits(config, HIGHEST)
    assert set(config.versions) == {"python", "rust", "node"}
    assert config.checks


def test_every_lockfile_is_named_and_every_package_in_them_can_be_fetched() -> None:
    config = own_config()

    assert sorted(config.lockfiles) == sorted(lockfiles_of(REPOSITORY))
    content = {name: (REPOSITORY / name).read_bytes() for name in config.lockfiles}
    assert sum(len(part) for part in content.values()) <= MAX_LOCKFILES_BYTES
    # Raises for a source that is no public registry, or a package without a hash.
    packages = locked_packages(content, config.versions)
    assert {package.toolchain for package in packages} == {"python", "rust", "node"}


def test_the_toolchains_are_those_the_repository_builds_with() -> None:
    """Fails when Rust or Python is raised here and not in the box's toolchains, which only a
    release of agent-microbox can do: then the checks in the box no longer match CI's."""
    versions = own_config().versions

    rust = tomllib.loads((REPOSITORY / "rust-toolchain.toml").read_text())["toolchain"]
    assert versions["rust"] == rust["channel"]
    python = (REPOSITORY / ".python-version").read_text().strip()
    assert versions["python"].startswith(f"{python}.")
    worker = json.loads((REPOSITORY / "workers/sandbox/package.json").read_text())
    major = re.fullmatch(r">=(\d+)\.\d+\.\d+ <(\d+)", worker["engines"]["node"])
    assert major is not None
    assert int(major[1]) <= int(versions["node"].split(".")[0]) < int(major[2])


def test_what_the_checks_leave_out_is_there_to_be_left_out() -> None:
    """pytest says nothing about ``--ignore`` or ``--deselect`` of something that is gone."""
    words = [word for check in own_config().checks for word in shlex.split(check.command)]
    ignored = [word.partition("=")[2] for word in words if word.startswith("--ignore=")]
    deselected = [word.partition("=")[2] for word in words if word.startswith("--deselect=")]

    assert ignored
    assert deselected
    for path in ignored:
        assert (REPOSITORY / path).is_file(), path
    for node in deselected:
        path, _, name = node.partition("::")
        assert re.search(rf"^def {name}\(", (REPOSITORY / path).read_text(), re.M), node


TESTS = """
import pytest

@pytest.fixture
def model():
    return "loaded"

@pytest.fixture
def agent(model):
    return model

def test_without():
    pass

def test_with_the_fixture_behind_another(agent):
    pass

@pytest.mark.parametrize("store", ["in-memory", "deployed"])
def test_each_store(store):
    pass
"""


def test_leave_out_leaves_out_by_fixture_and_by_parameter(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_bytes((REPOSITORY / "conftest.py").read_bytes())
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_some.py").write_text(TESTS)

    options = ["--collect-only", "-q", "-p", "no:cacheprovider"]
    options += ["--leave-out=model", "--leave-out=deployed"]
    listed = subprocess.run(  # noqa: S603 (this Python, fixed arguments)
        [sys.executable, "-m", "pytest", *options],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    lines = listed.stdout.splitlines()
    assert [line for line in lines if "::" in line] == [
        "test_some.py::test_without",
        "test_some.py::test_each_store[in-memory]",
    ]
    assert "2 deselected" in listed.stdout
