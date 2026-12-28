"""What becomes of a check box's report, and of a check box that fails (T1).

That the checks run as they should is the contract suite's
(``amp_sandbox.testing.contract.RepositoryConfigContract``).
"""

import base64
import dataclasses
import threading
from pathlib import Path

import pytest
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    Check,
    CheckResult,
    CheckStatus,
    DenialCounts,
    ExecResult,
    PackagesId,
    RunOutputs,
    RunRequest,
    RunStatus,
    RunSummary,
    SandboxId,
)
from amp_sandbox.checks import BoxedChecks, check_seconds, run_checks

TEST = Check("test", "pytest")
LINT = Check("lint", "ruff check")
REQUEST = RunRequest(
    run_id="run-1",
    agent=AgentDefinition("scripted", "scripted", ("amp-forwarder",), "key-proxy"),
    workspace_repository=Path("/nowhere").as_uri(),
    base_commit="a" * 40,
    task="true",
)


def line(index: object, code: object, ms: object, how: str, size: object, output: bytes) -> str:
    return f"{index} {code} {ms} {how} {size} {base64.b64encode(output).decode()}\n"


def results(report: str) -> tuple[CheckResult, ...]:
    return BoxedChecks((TEST, LINT)).results(report.encode())


def test_a_report_gives_each_checks_outcome() -> None:
    assert results(line(0, 0, 12, "ended", 3, b"ok\n") + line(1, 2, 7, "ended", 9, b"bad\n")) == (
        CheckResult(TEST, CheckStatus.PASSED, exit_code=0, duration_ms=12, output="ok\n"),
        CheckResult(
            LINT, CheckStatus.FAILED, exit_code=2, duration_ms=7, output="bad\n", omitted_bytes=5
        ),
    )


@pytest.mark.parametrize(
    "report",
    [
        "",
        "\0\xff",
        "passed\n",
        line(2, 0, 1, "ended", 0, b""),  # no such check
        line(-1, 0, 1, "ended", 0, b""),
        line(0, "", 1, "ended", 0, b""),
        line(0, 0, "9" * 5000, "ended", 0, b""),
        line(0, 0, 1, "passed", 0, b""),
        "0 0 1 ended 0 no base64!\n",
        "0 0 1 ended 1 a\n",
    ],
)
def test_an_improper_line_is_no_result(report: str) -> None:
    assert results(report) == ()


def test_a_check_without_an_exit_code_has_not_passed() -> None:
    [result] = results(line(0, "-", 0, "ended", 0, b""))

    assert result.status is CheckStatus.TIMED_OUT


def test_the_checks_leave_the_box_the_time_to_report() -> None:
    assert check_seconds(1800) == 1620
    assert check_seconds(60) == 30
    assert check_seconds(-5) == 1


class Box:
    """A backend whose check box ends as told."""

    max_bundle_bytes = 1
    why_no_process_recorder = None
    wall_clock_limit_s = 60.0

    def __init__(self, ends: RunOutputs | Exception) -> None:
        self._ends = ends
        self.request: RunRequest | None = None

    def start(self, request: RunRequest) -> SandboxId:
        self.request = request
        if isinstance(self._ends, Exception):
            raise self._ends
        return SandboxId("box")

    def exec(self, sandbox: SandboxId) -> ExecResult:
        return ExecResult(exit_code=0, limit_reached=False)

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        assert isinstance(self._ends, RunOutputs)
        return self._ends

    def stop(self, sandbox: SandboxId) -> None: ...

    def destroy(self, sandbox: SandboxId) -> None: ...

    def fetch_packages(self, request: RunRequest) -> PackagesId | None: ...

    def remove_packages(self, packages: PackagesId) -> None: ...

    def live(self) -> frozenset[SandboxId]:
        return frozenset()


def outputs(status: RunStatus, *found: CheckResult, error: str | None = None) -> RunOutputs:
    summary = RunSummary("run-1", status, error, 1, DenialCounts(0, 0, 0))
    return RunOutputs(b"", b"", summary, check_results=found)


def test_every_check_has_a_result_whatever_the_box_reports() -> None:
    passed = CheckResult(TEST, CheckStatus.PASSED, exit_code=0)
    box = Box(outputs(RunStatus.SUCCEEDED, passed))

    first, second = run_checks(box, REQUEST, b"patch", (TEST, LINT))

    assert box.request is not None
    assert (box.request.run_id, box.request.patch) == ("run-1", b"patch")
    assert first == passed
    assert (second.check, second.status) == (LINT, CheckStatus.ERROR)
    assert "did not report it" in (second.error or "")


def test_a_result_for_another_command_is_not_the_checks() -> None:
    other = CheckResult(Check("test", "true"), CheckStatus.PASSED, exit_code=0)

    [result] = run_checks(Box(outputs(RunStatus.SUCCEEDED, other)), REQUEST, b"patch", (TEST,))

    assert result.status is CheckStatus.ERROR


@pytest.mark.parametrize(
    ("ends", "status", "said"),
    [
        (BackendError("no node offers KVM"), CheckStatus.ERROR, "no node offers KVM"),
        (RuntimeError("a bug"), CheckStatus.ERROR, "a bug"),
        (
            outputs(RunStatus.LIMIT_REACHED, error="wall-clock limit reached"),
            CheckStatus.TIMED_OUT,
            "wall-clock limit reached",
        ),
    ],
)
def test_a_box_that_fails_gives_each_check_the_reason(
    ends: RunOutputs | Exception, status: CheckStatus, said: str
) -> None:
    found = run_checks(Box(ends), REQUEST, b"patch", (TEST, LINT))

    assert [(result.check, result.status) for result in found] == [(TEST, status), (LINT, status)]
    assert all(said in (result.error or "") for result in found)


def test_a_kill_that_comes_while_the_box_starts_ends_it_before_its_checks() -> None:
    class KilledAtStart(Box):
        """The kill asks for the sandboxes there are before this one is there."""

        def start(self, request: RunRequest) -> SandboxId:
            request.stopped.set()
            return super().start(request)

        def exec(self, sandbox: SandboxId) -> ExecResult:
            raise AssertionError("the checks ran")

    request = dataclasses.replace(REQUEST, stopped=threading.Event())

    [result] = run_checks(KilledAtStart(outputs(RunStatus.SUCCEEDED)), request, b"patch", (TEST,))

    assert result.status is CheckStatus.ERROR
    assert "before the task ran" in (result.error or "")
