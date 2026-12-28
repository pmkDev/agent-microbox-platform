"""The check box: a repository's own checks, run on an agent's patch in a fresh sandbox.

:func:`run_checks` is the caller's side: it starts the check box of a run through its backend
and always answers one result per check, whatever happens to the box.

:class:`BoxedChecks` is what the backends put into the box and get out of it. The box starts
from the start commit with the patch and with one directory of AMP's, which holds the commands
and an empty report. A shell script takes that directory away, runs one command after the other
in the workspace, and then puts the workspace back as it was, with the report filled in. So the
report is all that the box's patch holds, whatever the checks have built or deleted there, and
it leaves the box on the way that everything does.

The commands are the start commit's, never the patched ones. What the script cannot know is
whether the code under test tells the truth: that code runs as the same user, and can fake its
result like that of any test (docs/limits.md).
"""

import base64
import binascii
import contextlib
import dataclasses
import re
import secrets
from collections.abc import Mapping
from pathlib import Path

from amp_sandbox.backend import (
    BackendError,
    Check,
    CheckResult,
    CheckStatus,
    RunRequest,
    RunStatus,
    SandboxBackend,
)
from amp_sandbox.package_folder import BoxedPackages, is_late, problem_message
from amp_sandbox.repository_config import MAX_POLICY_BYTES, MICROBOX_POLICY
from amp_sandbox.run import execute_run
from amp_sandbox.workspace import commit_with_files, commit_with_patch, read_start_file

#: What all checks of a box may put into its report together. As base64 it stays below the
#: 1 MiB that agent-microbox allows a patch by default.
_MAX_OUTPUT_BYTES = 512 * 1024
#: The largest report: that, and what a line has besides.
MAX_REPORT_BYTES = 1024 * 1024
#: How much of a box's time is not the checks': its start, and putting the workspace back.
_RESERVE_S = 180.0

#: Runs in the workspace with the name of AMP's directory, the seconds for all checks, the most
#: bytes to keep of each output, and what defines `amp_install`, if the box has packages. When
#: their installation fails, no check runs and the report has one line that says why.
#: Everything is copied to the user's home first, because only a workspace that is as it was
#: makes a small patch. `timeout` starts each command in a process group of its own; what the
#: command left running there ends with it, so that it cannot disturb the next check. The
#: report's lines wait in a variable: a check may have filled the disk. The dots keep microbox
#: from stopping the box as idle while a check says nothing: that would lose every result, and
#: the time for the checks bounds it already. The `sleep` between them outlives the script, so it
#: may hold neither of the box's outputs: the box would wait.
_SCRIPT = r"""
set -u
aside=$(mktemp -d "$HOME/.amp-checks.XXXXXX") || exit 1
cp -a . "$aside/workspace" || exit 1
mv "./$1" "$aside/amp" || exit 1
rm -f .microbox.toml
[ ! -e "$aside/amp/policy" ] || mv "$aside/amp/policy" .microbox.toml || exit 1
(while sleep 60 >/dev/null 2>&1; do printf .; done) </dev/null &
trap "kill $! 2>/dev/null" EXIT
# Milliseconds since 1970. uutils prints `%3N` wrongly below 100 ms, and BusyBox may not know
# `%N` at all: then whole seconds have to do.
now_ms() {
  stamp=$(date +%s%N)
  case $stamp in
    *[!0-9]*) ;;
    ???????????????????) echo "${stamp%??????}" && return ;;
  esac
  echo "$(date +%s)000"
}
end=$(($(date +%s) + $2))
report=
index=0
if [ -n "$4" ]; then
  eval "$4"
  if ! amp_install "$2"; then
    report="packages $(head -c 8000 "$AMP_STATE/problem" | base64 -w 0)
"
    index=none
  fi
fi
while [ -e "$aside/amp/$index" ]; do
  left=$((end - $(date +%s)))
  if [ "$left" -le 0 ]; then
    report="$report$index - 0 late 0
"
  else
    began=$(now_ms)
    timeout -k 10 "$left" /bin/sh -c 'echo "$PPID" >"$1"; exec /bin/sh -c "$2"' \
      sh "$aside/group" "$(cat "$aside/amp/$index")" </dev/null >"$aside/output" 2>&1
    status=$?
    took=$(($(now_ms) - began))
    [ "$took" -ge 0 ] || took=0 # the clock was set back
    kill -KILL -- "-$(cat "$aside/group")" 2>/dev/null
    how=ended
    case $status in
      124 | 137) [ "$took" -lt $((left * 1000 - 100)) ] || how=late ;;
    esac
    report="$report$index $status $took $how $(($(wc -c <"$aside/output"))) $(
      tail -c "$3" "$aside/output" | base64 -w 0)
"
    rm -f "$aside/output"
  fi
  index=$((index + 1))
done
chmod -R u+rwX . 2>/dev/null
find . -mindepth 1 -delete
find "$aside/workspace" -mindepth 1 -maxdepth 1 -exec mv -t . -- {} + || exit 1
printf %s "$report" >"./$1/report"
"""

_LINE = re.compile(
    r"(\d{1,2}) (\d{1,3}|-) (\d{1,15}) (ended|late) (\d{1,15})(?: ([A-Za-z0-9+/=]*))?"
)
_LATE = "stopped: the time for the checks was used up"
_NOT_STARTED = "not started: the checks before it used up the time"


def check_seconds(left_s: float) -> int:
    """How long all checks of a box may take that has to be gone in ``left_s``."""
    return max(1, int(left_s - min(_RESERVE_S, left_s / 2)))


class BoxedChecks:
    """The ``checks`` of one check box, whose commit :meth:`commit` makes."""

    def __init__(self, checks: tuple[Check, ...], packages: BoxedPackages | None = None) -> None:
        self._checks = checks
        self._packages = packages
        # No repository has it, and no patch can.
        self._directory = f".amp-checks-{secrets.token_hex(8)}"

    @property
    def directory(self) -> str:
        """The name of AMP's directory in the workspace."""
        return self._directory

    @property
    def report(self) -> str:
        """The path of the report in the workspace."""
        return f"{self._directory}/report"

    def commit(self, git_dir: Path, work_tree: Path, start: str, patch: Path, policy: bytes) -> str:
        """Commit what the box starts from, in the checkout of the start commit: that commit
        with ``patch``, AMP's directory, and ``policy`` as its ``.microbox.toml``. Whatever the
        patched repository has there may not decide what the box can do; the script shows it to
        the checks. Raises BackendError."""
        patched = commit_with_patch(git_dir, work_tree, start, patch)
        files = {MICROBOX_POLICY: policy}
        own = read_start_file(git_dir, patched, MICROBOX_POLICY, max_bytes=MAX_POLICY_BYTES)
        if own is not None:
            files[f"{self._directory}/policy"] = own
        for index, check in enumerate(self._checks):
            files[f"{self._directory}/{index}"] = check.command.encode()
        # A file the commit has is in the box's patch, whatever the repository ignores.
        files[self.report] = b""
        return commit_with_files(git_dir, work_tree, patched, files)

    def script(self, seconds: int) -> tuple[str, ...]:
        """The command to run in the workspace; its output says nothing."""
        kept = _MAX_OUTPUT_BYTES // max(1, len(self._checks))
        install = "" if self._packages is None else self._packages.source
        numbers = (str(seconds), str(kept))
        return ("/bin/sh", "-c", _SCRIPT, "sh", self._directory, *numbers, install)

    def results(self, report: bytes) -> tuple[CheckResult, ...]:
        """What the untrusted ``report`` says, for each check that it has a proper line of."""
        results: dict[int, CheckResult] = {}
        lines = report.decode("ascii", errors="replace").split("\n")
        if self._packages is not None and lines[0].startswith("packages "):
            with contextlib.suppress(binascii.Error):
                problem = base64.b64decode(lines[0].split(" ")[1], validate=True)
                status, error = CheckStatus.ERROR, problem_message(problem)
                if is_late(problem):
                    status, error = CheckStatus.TIMED_OUT, f"not started: {error}"
                return tuple(CheckResult(check, status, error=error) for check in self._checks)
        for line in lines:
            found = _LINE.fullmatch(line)
            if found is None or int(found[1]) >= len(self._checks):
                continue
            try:
                output = base64.b64decode(found[6] or "", validate=True)
            except binascii.Error:
                continue
            check = self._checks[int(found[1])]
            result = CheckResult(
                check,
                CheckStatus.TIMED_OUT,
                duration_ms=int(found[3]),
                output=output.decode("utf-8", errors="replace"),
                omitted_bytes=max(0, int(found[5]) - len(output)),
                error=_NOT_STARTED if found[2] == "-" else _LATE,
            )
            if found[4] == "ended" and found[2] != "-":
                exit_code = int(found[2])
                status = CheckStatus.PASSED if exit_code == 0 else CheckStatus.FAILED
                result = dataclasses.replace(result, status=status, exit_code=exit_code, error=None)
            results[int(found[1])] = result
        return tuple(results[index] for index in sorted(results))


def run_checks(
    backend: SandboxBackend, request: RunRequest, patch: bytes, checks: tuple[Check, ...]
) -> tuple[CheckResult, ...]:
    """Run ``checks`` on ``patch``, which the run of ``request`` made, in a check box of their
    own. One result for each, also when there is no box or it does not come back."""
    found: Mapping[Check, CheckResult] = {}
    missing = CheckStatus.ERROR
    try:
        outputs = execute_run(backend, dataclasses.replace(request, patch=patch))
    except BackendError as error:
        reason = f"the check box failed: {error}"
    except Exception as error:
        # The run has ended all the same, and its patch is kept.
        reason = f"unexpected error in the check box: {error!r}"
    else:
        found = {result.check: result for result in outputs.check_results}
        reason = f"the check box did not report it: {outputs.summary.error or 'no reason given'}"
        if outputs.summary.status is RunStatus.LIMIT_REACHED:
            missing = CheckStatus.TIMED_OUT
            reason = f"the check box was stopped, its output is lost: {outputs.summary.error}"
    return tuple(found.get(check, CheckResult(check, missing, error=reason)) for check in checks)
