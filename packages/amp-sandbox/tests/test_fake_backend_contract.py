"""The SandboxBackend contract suite against the fake backend (T1)."""

from pathlib import Path

import pytest
from amp_sandbox.fake import FakeBackend
from amp_sandbox.repository_config import Toolchain
from amp_sandbox.testing.contract import (
    BackendConfig,
    MakeBackend,
    RepositoryConfigContract,
)


class TestFakeBackend(RepositoryConfigContract):
    # Its box is a directory: what is above the workspace in it, git's data included.
    box_root = ".."
    checks_limit_s = 4.0

    @pytest.fixture
    def make_backend(self, tmp_path_factory: pytest.TempPathFactory) -> MakeBackend:
        def make(config: BackendConfig) -> FakeBackend:
            return FakeBackend(
                model_credential=config.model_credential,
                wall_clock_limit_s=config.wall_clock_limit_s,
                toolchains={
                    Toolchain("python", version): stand_in(tmp_path_factory, version)
                    for version in ("3.12.0", "3.13.18")
                },
            )

        return make


def stand_in(directories: pytest.TempPathFactory, version: str) -> Path:
    """A directory of programs that says it is Python ``version``."""
    programs = directories.mktemp("toolchain")
    python = programs / "python3"
    python.write_text(f"#!/bin/sh\necho Python {version}\n")
    python.chmod(0o755)
    return programs
