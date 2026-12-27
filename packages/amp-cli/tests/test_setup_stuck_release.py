"""``./setup`` after helm was killed in the middle of a change (ticket #126): the release stays
``pending-…`` and helm refuses every later change to it, so setup names it and the command that
frees it. helm is a stand-in that prints what helm 4.3.3 printed on a k3s after a ``kill -9``."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

#: ``helm list --pending --no-headers``: name, namespace, revision, time, status, chart. A
#: release that failed as a whole is not pending: ``helmfile sync`` repairs it.
LISTED = {
    "pending-upgrade": "amp-key-proxy	amp      	2       	2026-12-27 17:19:25.800046752"
    " +0000 UTC	pending-upgrade 	c-0.1.0	           ",
    "pending-rollback": "amp-rag-agent	amp      	3       	2026-12-27 17:19:37.157875188"
    " +0000 UTC	pending-rollback	c-0.1.0	           ",
    "pending-install": "amp-smoke	amp-runs 	1       	2026-12-27 17:19:28.795437879"
    " +0000 UTC	pending-install 	c-0.1.0	           ",
}


def check(tmp_path: Path, *stuck: str, code: int = 0) -> tuple[int, str]:
    """``amp_no_stuck_release``, as ``./setup`` calls it."""
    tools = tmp_path / "amp" / "tools" / "bin"
    tools.mkdir(parents=True)
    (tmp_path / "listed").write_text("".join(LISTED[status] + "\n" for status in stuck))
    (tools / "helm").write_text(
        f'#!/bin/sh\n[ "$1" = list ] || exit 1\n'
        f'case "$*" in *--pending*) cat "{tmp_path}/listed" ;; esac\nexit {code}\n'
    )
    (tools / "helm").chmod(0o755)
    done = subprocess.run(  # noqa: S603
        [
            "/bin/bash",
            "-c",
            'set -euo pipefail; AMP_ROOT=$1; . "$1/deploy/lib.sh"; amp_no_stuck_release',
            "setup",
            str(ROOT),
        ],
        env={"PATH": "/usr/bin:/bin", "HOME": "/", "AMP_STATE_DIR": str(tmp_path / "amp")},
        check=False,
        capture_output=True,
        text=True,
    )
    return done.returncode, done.stderr


@pytest.mark.parametrize(
    ("status", "command"),
    [
        ("pending-upgrade", "helm rollback amp-key-proxy --namespace amp\n"),
        ("pending-rollback", "helm rollback amp-rag-agent --namespace amp\n"),
        # There is no revision to go back to: helm answers "release has no 0 version".
        ("pending-install", "helm uninstall amp-smoke --namespace amp-runs\n"),
    ],
)
def test_a_stuck_release_is_named_with_the_command_that_frees_it(
    tmp_path: Path, status: str, command: str
) -> None:
    returncode, output = check(tmp_path, status)

    assert returncode == 1
    # The helm and the kubeconfig of ./setup: the user may have neither.
    prefix = f"KUBECONFIG={tmp_path}/amp/kubeconfig {tmp_path}/amp/tools/bin/"
    assert prefix + command in output


def test_every_stuck_release_is_named(tmp_path: Path) -> None:
    _, output = check(tmp_path, *LISTED)

    assert output.count("KUBECONFIG=") == len(LISTED)


def test_nothing_stuck_is_no_reason_to_stop(tmp_path: Path) -> None:
    assert check(tmp_path) == (0, "")


def test_setup_stops_when_helm_cannot_say(tmp_path: Path) -> None:
    assert check(tmp_path, code=1)[0] == 1


def test_setup_looks_for_them_before_it_builds_and_changes_anything_in_the_cluster() -> None:
    script = (ROOT / "setup").read_text()

    steps = ["did not become Ready", "\namp_no_stuck_release\n", "\namp_upstream_configure\n"]
    assert sorted(steps, key=script.index) == steps
