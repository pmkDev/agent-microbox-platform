"""The microVM backend's runner of a check box: what runs in the pod of a run's checks.

It is the run's :class:`~amp_sandbox.microvm_runner.Runner` with three differences. It starts
microbox from the start commit with the agent's patch (:mod:`amp_sandbox.checks`), it runs the
start commit's checks and not a task, and the box gets microbox's ``offline`` profile and
nothing else: no host, no model, no key. Its pod has no forwarder either.

What the box may do is the start commit's to say, and only its size and its toolchains are. An
agent's patch can change ``.amp.toml`` and ``.microbox.toml``; both are read from the start
commit here, and microbox gets a ``.microbox.toml`` of AMP's instead of the patched one. So
neither a host to reach nor a hook that would run in this pod comes from the repository.
"""

import shlex
from pathlib import Path
from typing import Any

from amp_sandbox.backend import BackendError
from amp_sandbox.checks import MAX_REPORT_BYTES, BoxedChecks, check_seconds
from amp_sandbox.microvm_runner import (
    PATCH_NAME,
    WORKSPACE_DIR,
    RunInput,
    Runner,
    limits_policy,
)
from amp_sandbox.repository_config import (
    RepositoryConfig,
    check_limits,
    read_repository_config,
    with_microbox_policy,
)
from amp_sandbox.workspace import read_patched_file

#: microbox's profile without any egress.
OFFLINE = "offline"


class CheckRunner(Runner):
    """The checks of one run, in the pod of its check box."""

    def __init__(
        self, run: RunInput, *, patch: Path = WORKSPACE_DIR / PATCH_NAME, **options: Any
    ) -> None:
        super().__init__(run, **options)
        self.patch = patch
        self.checks = BoxedChecks(())

    def _configure(self) -> None:
        git_dir, start = self.repo / ".git", self.run.base_commit
        config = read_repository_config(git_dir, start) or RepositoryConfig()
        check_limits(config, self.run.max_limits)
        self.config = with_microbox_policy(config, git_dir, start)
        self._take_packages(config)
        self.checks = BoxedChecks(config.checks, self.packages)
        policy = limits_policy(self.config.limits, self.run.wall_clock_limit_ms)
        self.microbox_base = self.checks.commit(
            git_dir, self.repo, start, self.patch, policy.encode()
        )

    def _forwarder_listens(self) -> bool:
        """There is none to wait for."""
        return True

    def _task(self) -> str:
        left_s = (self.run.wall_clock_limit_ms - self.elapsed_ms()) / 1000
        return shlex.join(self.checks.script(check_seconds(left_s)))

    def _profiles(self) -> tuple[str, ...]:
        return (OFFLINE,)

    def _take_patch(self, patch: Path) -> None:
        """Take the report out of the box's patch; the rest of the patch is nobody's."""
        name = self.checks.report
        try:
            report = read_patched_file(
                self.repo / ".git", self.microbox_base, patch, name, max_bytes=MAX_REPORT_BYTES
            )
        except BackendError:
            return  # The checks without a result are errors.
        self.outcome.check_results = self.checks.results(report or b"")
