"""``./setup`` builds its images in parallel (``deploy/images.sh``, ticket #39), with
stand-ins for docker and k3s."""

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

#: A stand-in docker: a build takes $BUILD_SECONDS, or as long as $SLOW says for its
#: image, and fails for the image $BROKEN names. It logs each start, end and stop, and prints
#: the network of its build steps.
DOCKER = """#!/bin/bash
case "$1" in
  build)
    network=default
    while [ $# -gt 0 ]; do
      [ "$1" = --tag ] && ref=$2
      [ "$1" = --network ] && network=$2
      shift
    done
    echo "network $network"
    name=${ref#localhost/amp/} name=${name%%:*}
    echo "start $name" >>"$STUB_LOG"
    trap 'echo "stop $name" >>"$STUB_LOG"; kill $!; exit 143' TERM
    echo "building $name"
    [ "$name" = "$BROKEN" ] && { echo "error: no such crate" >&2; exit 1; }
    [ "$name" = "$SLOW" ] && BUILD_SECONDS=30
    sleep "$BUILD_SECONDS" & wait $!
    echo "end $name" >>"$STUB_LOG" ;;
  save) echo "$2" ;;
esac
"""
K3S = """#!/bin/bash
ref=$(cat)
[ "$ref" = "$NOT_IMPORTED" ] && { echo "ctr: no space left" >&2; exit 1; }
echo "import $ref" >>"$STUB_LOG"
"""

#: Lite mode's firewall is in place when $FIREWALL is its chain.
IPTABLES = """#!/bin/bash
[ "${*: -2}" = "-S $FIREWALL" ]
"""

SCRIPT = """
set -euo pipefail
AMP_ROOT=$1; shift
. "$AMP_ROOT/deploy/lib.sh"
. "$AMP_ROOT/deploy/images.sh"
amp_sudo() { "$@"; }
mkdir -p "$AMP_STATE_DIR"
amp_build_images "$@"
echo "after the builds"
"""

NAMES = ("alpha", "beta", "gamma", "delta")


class Setup:
    """One run of ``amp_build_images`` for the images of :data:`NAMES`."""

    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path / "state"
        self.log = tmp_path / "stub.log"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, text in (("docker", DOCKER), ("k3s", K3S), ("iptables", IPTABLES)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)

    def start(self, limit: int, seconds: float = 0.2, **stub: str) -> subprocess.Popen[str]:
        images = [f"{name} {name}/Dockerfile localhost/amp/{name}:src-1" for name in NAMES]
        environment = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "AMP_STATE_DIR": str(self.state),
            "STUB_LOG": str(self.log),
            "BUILD_SECONDS": str(seconds),
            "BROKEN": "",
            "SLOW": "",
            "NOT_IMPORTED": "",
            "FIREWALL": "none",
            **stub,
        }
        # lib.sh puts AMP's own tools first in PATH; the state directory has none here.
        return subprocess.Popen(  # noqa: S603
            ["/bin/bash", "-c", SCRIPT, "setup", str(ROOT), str(limit), *images],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )  # fmt: skip

    def events(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def recorded(self) -> list[str]:
        return (self.state / "built-images").read_text().splitlines()


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def _most_at_once(events: list[str]) -> int:
    now = most = 0
    for event in events:
        now += {"start": 1, "end": -1}.get(event.split()[0], 0)
        most = max(most, now)
    return most


@pytest.mark.parametrize("limit", [1, 2, 4])
def test_the_images_build_in_parallel_up_to_the_limit(setup: Setup, limit: int) -> None:
    run = setup.start(limit)
    out, err = run.communicate(timeout=30)

    assert run.returncode == 0, err
    assert "after the builds" in out
    events = setup.events()
    assert _most_at_once(events) == limit
    for name in NAMES:
        # Each is imported into k3s once, after its build.
        imported = events.index(f"import localhost/amp/{name}:src-1")
        assert events.index(f"end {name}") < imported
        assert re.search(rf"\[done\] localhost/amp/{name}:src-1 imported into k3s \(built", out)
    assert len(events) == 3 * len(NAMES)
    assert sorted(setup.recorded()) == sorted(f"localhost/amp/{name}:src-1" for name in NAMES)


@pytest.mark.parametrize(
    ("firewall", "network"), [("none", "default"), ("AMP-LITE-FORWARD", "host")]
)
def test_behind_lite_modes_firewall_build_steps_use_this_machines_network(
    setup: Setup, firewall: str, network: str
) -> None:
    run = setup.start(4, FIREWALL=firewall)
    _, err = run.communicate(timeout=30)

    assert run.returncode == 0, err
    for name in NAMES:
        assert f"network {network}\n" in (setup.state / f"build-{name}.log").read_text()


def test_a_failed_build_names_its_image_shows_its_error_and_stops_the_others(
    setup: Setup,
) -> None:
    started = time.monotonic()
    run = setup.start(3, BROKEN="beta", SLOW="alpha")
    out, err = run.communicate(timeout=20)

    assert run.returncode != 0
    assert time.monotonic() - started < 15
    assert "after the builds" not in out
    assert "beta" in err
    assert "error: no such crate" in err
    assert "stop alpha" in setup.events()
    # Teardown finds every image a build may have left behind.
    assert "localhost/amp/alpha:src-1" in setup.recorded()


def test_a_failed_import_names_its_image_and_stops_the_builds(setup: Setup) -> None:
    run = setup.start(2, SLOW="alpha", NOT_IMPORTED="localhost/amp/beta:src-1")
    out, err = run.communicate(timeout=20)

    assert run.returncode != 0
    assert "after the builds" not in out
    assert "cannot import localhost/amp/beta:src-1 into k3s" in err
    assert "stop alpha" in setup.events()


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_an_aborted_setup_leaves_no_build_running(setup: Setup, stop: signal.Signals) -> None:
    run = setup.start(2, seconds=30)
    deadline = time.monotonic() + 10
    while sum(event.startswith("start") for event in setup.events()) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(0.2)
    if stop is signal.SIGINT:
        os.killpg(run.pid, stop)  # Ctrl-C reaches the whole process group
    else:
        run.send_signal(stop)
    run.communicate(timeout=10)

    assert run.returncode != 0
    assert {"stop alpha", "stop beta"} <= set(setup.events())
    assert not any(event.startswith("import") for event in setup.events())
    assert {"localhost/amp/alpha:src-1", "localhost/amp/beta:src-1"} <= set(setup.recorded())
