"""Lite mode's sidecar guard (deploy/lite-sidecar-guard.sh, ADR-0016) when something goes
wrong once: the sidecar is sealed while its sandbox still waits, T1.

The guard runs as ``./setup`` starts it, with a ``docker`` of this test's own that has one
sidecar and does what the test says. That the rules hold in a real sidecar, and that no agent
runs without them, is T2 (``t2_container_backend.py``).
"""

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[3] / "deploy" / "lite-sidecar-guard.sh"
GUARD_LOG = GUARD.with_name("lite-guard-log.sh")
SIDECAR = "5" * 64
SANDBOX = "6" * 64
NAME = "workerd-amp-sandbox-RunSandbox-1-proxy"
#: amp-sandbox-prepare gives up after this long (workers/sandbox/container).
SANDBOX_WAITS_S = 30

# One sidecar, which starts when the guard listens for events. $FAKE holds what the test asks
# for: `<command>-fails` is how often that command fails; `<command>-hangs` makes the next one
# about the sidecar hang; `gone` is there once the sidecar is removed.
_DOCKER = r"""#!/usr/bin/env bash
set -eu
command=$1
echo "$command" >>"$FAKE/calls"
left=$(cat "$FAKE/$command-fails" 2>/dev/null || echo 0)
if [ "$left" -gt 0 ]; then
  echo $((left - 1)) >"$FAKE/$command-fails"
  echo "Error response from daemon: not now" >&2
  exit 1
fi
if [ -e "$FAKE/$command-hangs" ] && [[ "$*" = *"$SIDECAR"* ]]; then
  rm "$FAKE/$command-hangs"
  exec sleep 60
fi
case $command in
  events)
    printf '%s' "${LINE:0:40}"
    sleep "$PAUSE"
    printf '%s\n' "${LINE:40}"
    exec sleep 60
    ;;
  ps)
    # The guard's first look, for sidecars from before it, finds none.
    [[ "$*" != *"$SIDECAR"* ]] || [ -e "$FAKE/gone" ] || echo "$SIDECAR"
    ;;
  inspect)
    if [ "${!#}" = "$SANDBOX" ]; then printf '%s\n' "PATH=/bin" $SIZE; exit; fi
    [ "${!#}" = "$SIDECAR" ] || { echo "Error: No such container: ${!#}" >&2; exit 1; }
    printf '%s\n' 172.17.0.1 --http-egress-port 40001 --docker-gateway-cidr 172.17.0.0/16
    ;;
  info) echo 4 ;;
  update) echo "$*" >"$FAKE/updated" ;;
esac
"""


class Guard:
    """A running guard; ``log`` is what it wrote."""

    def __init__(self, folder: Path, log: Path) -> None:
        self.folder, self._log = folder, log

    @property
    def log(self) -> str:
        return self._log.read_text()

    def calls(self, command: str) -> int:
        calls = self.folder / "calls"
        return calls.read_text().split().count(command) if calls.exists() else 0

    def says(self, words: str, within_s: float = SANDBOX_WAITS_S) -> bool:
        deadline = time.monotonic() + within_s
        while words not in self.log:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)
        return True


Start = Callable[..., Guard]


@pytest.fixture
def start(tmp_path: Path, request: pytest.FixtureRequest) -> Start:
    """``start(<command>=<how often it fails>, pause=<seconds in the middle of the event>)``"""

    def run(
        pause: float = 0, line: str = f"{SIDECAR} {NAME}", size: str = "", **fails: int
    ) -> Guard:
        docker = tmp_path / "bin" / "docker"
        docker.parent.mkdir()
        docker.write_text(_DOCKER)
        docker.chmod(0o755)
        for command, times in fails.items():
            (tmp_path / f"{command}-fails").write_text(str(times))
        log = tmp_path / "guard.log"
        with log.open("wb") as output:
            process = subprocess.Popen(  # noqa: S603 - the repository's own script
                [str(GUARD), "sleep", "60"],
                stdout=output,
                stderr=subprocess.STDOUT,
                env={
                    **os.environ,
                    "PATH": f"{docker.parent}:{os.environ['PATH']}",
                    "FAKE": str(tmp_path),
                    "SIDECAR": SIDECAR,
                    "SANDBOX": SANDBOX,
                    "SIZE": size,
                    "LINE": line,
                    "PAUSE": str(pause),
                },
                start_new_session=True,
            )

        def stop() -> None:
            os.killpg(process.pid, 9)
            process.wait()

        request.addfinalizer(stop)
        return Guard(tmp_path, log)

    return run


@pytest.mark.parametrize("command", ["inspect", "exec"])
def test_a_sidecar_whose_first_attempt_fails_is_sealed_while_its_sandbox_waits(
    start: Start, command: str
) -> None:
    guard = start(**{command: 1})

    assert guard.says("] sealed: 555555555555, egress port 40001"), guard.log
    assert "NOT sealed: 555555555555" in guard.log


def test_an_attempt_that_hangs_leaves_time_for_another(start: Start, tmp_path: Path) -> None:
    (tmp_path / "exec-hangs").touch()
    (tmp_path / "ps-hangs").touch()

    guard = start()

    assert guard.says("] sealed: 555555555555, egress port 40001"), guard.log
    assert "NOT sealed: 555555555555, egress port 40001, nothing after 8 seconds" in guard.log
    assert not (tmp_path / "ps-hangs").exists()


def test_a_sidecar_is_sealed_when_its_start_event_arrives_in_two_parts(start: Start) -> None:
    """The guard stops waiting for events every 2 seconds to look whether wrangler dev still
    runs. What it had read of an event by then is not lost."""
    guard = start(pause=3)

    assert guard.says("] sealed: 555555555555, egress port 40001", 10), guard.log


def test_a_sidecar_that_cannot_be_sealed_is_never_called_sealed_and_is_left_once_it_is_gone(
    start: Start,
) -> None:
    guard = start(exec=1000)
    assert guard.says("NOT sealed: 555555555555"), guard.log

    (guard.folder / "gone").touch()

    assert guard.says("gave up: 555555555555", 5), guard.log
    tried = guard.calls("exec")
    time.sleep(1.5)
    assert guard.calls("exec") == tried
    assert "] sealed:" not in guard.log


def test_the_guard_s_lines_are_shown_with_what_went_wrong(start: Start) -> None:
    guard = start(exec=1)
    assert guard.says("] sealed: 555555555555"), guard.log

    shown = subprocess.run(  # noqa: S603 - the repository's own script
        [str(GUARD_LOG), str(guard.folder / "guard.log")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert "Error response from daemon: not now\n[amp-lite-guard] NOT sealed: 5555" in shown
    assert "[amp-lite-guard] sealed: 555555555555" in shown


def test_an_early_failure_is_shown_however_many_sidecars_follow(tmp_path: Path) -> None:
    log = tmp_path / "wrangler.log"
    later = "[wrangler:info] POST /v1/sandboxes 201\n[amp-lite-guard] sealed: 1, egress port 2\n"
    log.write_text("why\n[amp-lite-guard] NOT sealed: 5, egress port 6\n" + later * 200)

    shown = subprocess.run(  # noqa: S603 - the repository's own script
        [str(GUARD_LOG), str(log)], capture_output=True, text=True, check=True
    ).stdout

    assert "why\n[amp-lite-guard] NOT sealed: 5" in shown


def test_a_missing_log_hides_no_failure_before_it(tmp_path: Path) -> None:
    shown = subprocess.run(  # noqa: S603 - the repository's own script
        [str(GUARD_LOG), str(tmp_path / "none.log")], capture_output=True, text=True, check=True
    )
    assert "no line of the guard" in shown.stdout


@pytest.mark.parametrize(("vcpus", "given"), [(2, 2), (8, 4)])
def test_a_sandbox_gets_the_size_its_repository_named(
    start: Start, tmp_path: Path, vcpus: int, given: int
) -> None:
    """On a machine with 4 CPUs, of which Docker gives no more; and again after a failure."""
    guard = start(
        line=f"{SANDBOX} {NAME.removesuffix('-proxy')}",
        size=f"AMP_MEMORY_MIB=5120 AMP_VCPUS={vcpus}",
        update=1,
    )

    assert guard.says("] limited: 666666666666, 5120 MiB"), guard.log
    size = f"--memory 5120m --memory-swap 5120m --cpus {given}"
    assert (tmp_path / "updated").read_text() == f"update {size} {SANDBOX}\n"


def test_a_sandbox_without_a_size_is_left_alone(start: Start, tmp_path: Path) -> None:
    guard = start(line=f"{SANDBOX} {NAME.removesuffix('-proxy')}")

    deadline = time.monotonic() + 10
    while guard.calls("inspect") == 0 and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.5)
    assert guard.calls("inspect") == 1
    assert guard.calls("update") == 0
