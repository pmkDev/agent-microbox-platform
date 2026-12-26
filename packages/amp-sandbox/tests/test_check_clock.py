"""The check box's script and the ``date`` of its box (T1).

The script times each check with the ``date`` of the box's own image. A stand-in ``date`` here
tells the time that a file says, printed the way one real ``date`` or another prints it, and a
check writes that file to let time pass.
"""

import json
import os
from pathlib import Path

import pytest
from amp_sandbox.backend import AgentDefinition, Check, CheckResult, CheckStatus, RunRequest
from amp_sandbox.checks import run_checks
from amp_sandbox.fake import FakeBackend
from amp_sandbox.testing.contract import commit_all, git

#: What ``+%s%N`` and ``+%s%3N`` print after the seconds, from the nine digits in ``$n``.
DATES = {
    "gnu": ("$n", "${n%??????}"),
    # uutils 0.9.0: below 100 ms the zeros end up behind the number, 45 ms reads as 450.
    "uutils": ("$n", """$(printf %-3s "$((1$n / 1000000 - 1000))" | tr ' ' 0)"""),
    # BusyBox built without nanoseconds, as Ubuntu builds it: `%N` stays as it is.
    "busybox": ("%N", "%3N"),
}


#: What the run's agent did does not matter here; there only has to be a patch.
PATCH = b"diff --git a/added b/added\nnew file mode 100644\nindex 0000000..e69de29\n"


def checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, date: str, start: str, end: str
) -> CheckResult:
    """The result of a check during which the clock of its box goes from ``start`` to ``end``,
    in a box whose ``date`` is ``date``."""
    clock = tmp_path / "clock"
    clock.write_text(f"{start}\n")
    nanos, millis = DATES[date]
    stand_in = tmp_path / "bin" / "date"
    stand_in.parent.mkdir()
    stand_in.write_text(
        f"""#!/bin/sh
read -r s n <"{clock}"
case $1 in
  +%s) echo "$s" ;;
  +%s%N) echo "$s{nanos}" ;;
  +%s%3N) echo "$s{millis}" ;;
  *) exit 1 ;;
esac
"""
    )
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}")

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    command = f"echo {end} >{clock}"
    (repo / ".amp.toml").write_text(f"[checks]\ntest = {json.dumps(command)}\n")
    commit = commit_all(repo, "checks")
    request = RunRequest(
        run_id="run-1",
        agent=AgentDefinition("scripted", "scripted", ("amp-forwarder",), "key-proxy"),
        workspace_repository=repo.as_uri(),
        base_commit=commit,
        task="true",
    )
    backend = FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=600)
    [result] = run_checks(backend, request, PATCH, (Check("test", command),))
    return result


@pytest.mark.parametrize(
    ("date", "start", "end", "took_ms"),
    [
        ("gnu", "1700000000 095000000", "1700000000 105000000", 10),
        # Read as .950 and .105: the time seems to go back.
        ("uutils", "1700000000 095000000", "1700000000 105000000", 10),
        # Read as .500 and .600.
        ("uutils", "1700000000 005000000", "1700000000 600000000", 595),
        # Whole seconds are all that this date can tell.
        ("busybox", "1700000000 095000000", "1700000003 200000000", 3000),
    ],
)
def test_a_check_keeps_its_result_and_its_duration_with_each_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date: str,
    start: str,
    end: str,
    took_ms: int,
) -> None:
    result = checked(tmp_path, monkeypatch, date, start, end)

    assert (result.status, result.duration_ms) == (CheckStatus.PASSED, took_ms), result


@pytest.mark.parametrize(
    ("start", "end", "took_ms"),
    [
        ("1700000000 500000000", "1699999999 000000000", 0),
        # A box that learns the time while a check runs.
        ("3 000000000", "1798228663 000000000", 1_798_228_660_000),
    ],
)
def test_a_clock_that_is_set_during_a_check_does_not_cost_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, end: str, took_ms: int
) -> None:
    result = checked(tmp_path, monkeypatch, "gnu", start, end)

    assert (result.status, result.duration_ms) == (CheckStatus.PASSED, took_ms), result
