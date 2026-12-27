"""``./teardown`` with a k3s that was there before ``./setup`` (ticket #88): what is in a k3s
that does not answer is still there, so teardown must neither call it gone nor forget what
setup created. The script itself runs; the cluster and the host's tools are stand-ins."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

#: A k3s kept in files: it answers while ``up`` is there, to the kubeconfig that ``accepts``
#: names, and holds one file per namespace. At the call that ``stops-at`` names it stops.
K3S = """#!/bin/bash
[ "$1" = kubectl ] || exit 0
[ -e "$CLUSTER/stops-at" ] && [[ $* = *"$(cat "$CLUSTER/stops-at")"* ]] && rm "$CLUSTER/up"
[ -e "$CLUSTER/up" ] && [ "$(cat "$KUBECONFIG")" = "$(cat "$CLUSTER/accepts")" ] || exit 1
case "$*" in
  *"get namespace "*) [ -e "$CLUSTER/namespaces/${*: -1}" ] ;;
  *"delete --filename"*) rm -f "$CLUSTER"/namespaces/* ;;
esac
"""
#: As root or not, the test reads and changes nothing of the machine it runs on.
STUBS = {
    "k3s": K3S,
    "sudo": '#!/bin/bash\n[ "$1" = -n ] && shift\nexec "$@"\n',
    "id": '#!/bin/sh\n[ "$1" = -u ] && echo 1000\n',
    "docker": "#!/bin/sh\nexit 1\n",
    "iptables": "#!/bin/sh\nexit 1\n",
    "ip6tables": "#!/bin/sh\nexit 1\n",
    "pgrep": "#!/bin/sh\nexit 1\n",
}


class Machine:
    """A machine whose k3s was there before AMP was set up in it."""

    def __init__(self, root: Path) -> None:
        self.cluster = root / "cluster"
        self.state = root / "state"
        self.k3s_kubeconfig = root / "k3s.yaml"
        self._bin = root / "bin"
        self._checkout = root / "checkout"
        (self.cluster / "namespaces").mkdir(parents=True)
        for namespace in ("amp", "amp-runs", "amp-monitoring"):
            (self.cluster / "namespaces" / namespace).touch()
        (self.cluster / "accepts").write_text("one")
        self.k3s_kubeconfig.write_text("one")
        self.state.mkdir()
        (self.state / "kubeconfig").write_text("one")
        (self.state / "mode").write_text("lite\n")
        self._bin.mkdir()
        for name, text in STUBS.items():
            (self._bin / name).write_text(text)
            (self._bin / name).chmod(0o755)
        # A checkout of its own, because teardown removes local/corpus from it.
        self._checkout.mkdir()
        (self._checkout / "deploy").symlink_to(ROOT / "deploy")
        (self._checkout / "teardown").write_text((ROOT / "teardown").read_text())
        self.corpus = self._checkout / "local" / "corpus"
        self.corpus.mkdir(parents=True)

    def starts(self) -> None:
        (self.cluster / "up").touch()

    def refuses_sudo(self) -> None:
        (self._bin / "sudo").write_text(
            "#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n"
        )

    def loses_k3s(self) -> None:
        (self._bin / "k3s").unlink()

    def namespaces(self) -> list[str]:
        return sorted(path.name for path in (self.cluster / "namespaces").iterdir())

    def teardown(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["/bin/bash", str(self._checkout / "teardown"), "--non-interactive"],
            env={
                **os.environ,
                "PATH": f"{self._bin}:/usr/bin:/bin",
                "CLUSTER": str(self.cluster),
                "AMP_STATE_DIR": str(self.state),
                "AMP_K3S_KUBECONFIG": str(self.k3s_kubeconfig),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
            timeout=60,
        )


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


def test_a_stopped_k3s_may_still_hold_amp(machine: Machine) -> None:
    done = machine.teardown()

    assert done.returncode == 1, done.stdout
    assert "AMP may still be installed" in done.stdout
    assert "sudo systemctl start k3s" in done.stdout
    assert "nothing of AMP is left" not in done.stdout
    # Stopped before it changed anything, so the next run still knows what setup created.
    assert (machine.state / "mode").exists()
    assert machine.corpus.exists()


def test_a_second_run_after_k3s_has_started_removes_everything(machine: Machine) -> None:
    assert machine.teardown().returncode == 1
    machine.starts()

    done = machine.teardown()

    assert done.returncode == 0, done.stdout
    assert "nothing of AMP is left" in done.stdout
    assert machine.namespaces() == []
    assert not machine.state.exists()
    assert not machine.corpus.exists()


def test_a_stopped_k3s_is_no_success_without_a_state_directory_either(machine: Machine) -> None:
    """Another user's teardown, or one after the directory was lost."""
    (machine.state / "kubeconfig").unlink()

    done = machine.teardown()

    assert done.returncode == 1, done.stdout
    assert "AMP may still be installed" in done.stdout


def test_without_sudo_it_does_not_call_a_running_k3s_stopped(machine: Machine) -> None:
    machine.starts()
    machine.refuses_sudo()
    (machine.state / "kubeconfig").unlink()

    done = machine.teardown()

    assert done.returncode == 1, done.stdout
    assert "sudo refuses" in done.stdout
    assert "systemctl start k3s" not in done.stdout
    assert (machine.state / "mode").exists()


def test_a_k3s_that_stops_meanwhile_may_still_hold_amp(machine: Machine) -> None:
    machine.starts()
    (machine.cluster / "stops-at").write_text("get secrets")

    done = machine.teardown()

    assert done.returncode == 1, done.stdout
    assert "AMP may still be installed" in done.stdout
    assert (machine.state / "mode").exists()


def test_a_kubeconfig_that_no_longer_fits_does_not_hide_a_running_k3s(machine: Machine) -> None:
    """Otherwise "start k3s and run it again" would lead nowhere."""
    machine.starts()
    (machine.state / "kubeconfig").write_text("of the k3s before")

    done = machine.teardown()

    assert done.returncode == 0, done.stdout
    assert machine.namespaces() == []


def test_without_k3s_there_is_no_cluster_to_clean(machine: Machine) -> None:
    machine.loses_k3s()

    done = machine.teardown()

    assert done.returncode == 0, done.stdout
    assert "k3s is not installed" in done.stdout
    assert not machine.state.exists()
