"""The SandboxBackend contract suite against the fake backend (T1)."""

import pytest
from amp_sandbox.fake import FakeBackend
from amp_sandbox.testing.contract import BackendConfig, BackendContract, MakeBackend


class TestFakeBackend(BackendContract):
    # Its box is a directory: what is above the workspace in it, git's data included.
    box_root = ".."

    @pytest.fixture
    def make_backend(self) -> MakeBackend:
        def make(config: BackendConfig) -> FakeBackend:
            return FakeBackend(
                model_credential=config.model_credential,
                wall_clock_limit_s=config.wall_clock_limit_s,
            )

        return make
