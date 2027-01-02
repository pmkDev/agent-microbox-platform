"""``deploy/check-network-policies.sh`` (ticket #143) against a stand-in kubectl: every probe pod
is started before the first is read, and one that sees another network, fails or never ends
fails the script by name. What the pods really see is T2's to show."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "check-network-policies.sh"

#: Answers what the script asks. A probe pod sees what the file ``network`` says of it, and all
#: closed without an entry there.
KUBECTL = r"""
import json, re, sys
from pathlib import Path

state = Path(__file__).parent
arguments = sys.argv[1:]
line = " ".join(arguments)
with open(state / "calls", "a") as calls:
    if arguments[0] == "apply":
        manifest = sys.stdin.read()
        name = re.search(r"^  name: (\S+)$", manifest, re.M)[1]
        targets = re.findall(r'^        - "(.*)"$', manifest, re.M)
        (state / f"{name}.targets").write_text(json.dumps(targets))
        assert "time.sleep(20)" in manifest
        print("start", name, file=calls)
        sys.exit()
    if arguments[:2] == ["get", "pod"]:
        name = arguments[4]
        network = json.loads((state / "network").read_text())
        targets = json.loads((state / f"{name}.targets").read_text())
        closed = " ".join(f"{target}=closed" for target in targets)
        phase, message = network.get(name, ["Succeeded", closed])
        print("read", name, file=calls)
        print(phase if "phase" in line else message, end="")
        sys.exit()
    if arguments[:2] == ["delete", "pod"]:
        print("delete", arguments[4], file=calls)
        sys.exit()
answers = {
    "configmap amp-smoke": "localhost/amp/cli:test",
    "endpointslices": "10.0.0.1:6443",
    "configmap amp-key-proxy": 'url = "http://amp-mock-model.amp.svc:8080"\n',
    "configmap amp-forwarder": "",
    "deployment amp-sandbox-service": "true",
}
for what, answer in answers.items():
    if what in line:
        print(answer, end="")
        sys.exit()
sys.exit(1)  # No monitoring.
"""

Network = dict[str, list[str]]


class Cluster:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        (directory / "kubectl.py").write_text(KUBECTL)
        # `sleep` lets the script's own clock pass instead of waiting.
        sleep = directory / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)

    def check(self, network: Network, script: str | None = None) -> tuple[int, str, str]:
        (self.directory / "network").write_text(json.dumps(network))
        (self.directory / "calls").write_text("")
        text = script or SCRIPT.read_text(encoding="utf-8")
        done = subprocess.run(  # noqa: S603
            ["/bin/bash", "-c", text],
            env={
                **os.environ,
                "PATH": f"{self.directory}:{os.environ['PATH']}",
                "KUBECTL": f"{sys.executable} {self.directory / 'kubectl.py'}",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout, done.stderr

    def calls(self, what: str) -> list[str]:
        lines = (self.directory / "calls").read_text().splitlines()
        return [line.split()[1] for line in lines if line.startswith(f"{what} ")]


@pytest.fixture
def cluster(tmp_path: Path) -> Cluster:
    return Cluster(tmp_path)


@pytest.fixture
def right(cluster: Cluster) -> Network:
    """What the script expects of each probe, as it says itself when all is closed."""
    code, _, err = cluster.check({})
    assert code == 1
    failed = [line.split(": expected ") for line in err.splitlines() if line.startswith("FAIL ")]
    return {name.split()[1]: ["Succeeded", expected] for name, expected in failed}


def test_every_probe_starts_before_the_first_is_read(cluster: Cluster, right: Network) -> None:
    code, out, err = cluster.check(right)

    assert (code, err) == (0, "")
    assert "every NetworkPolicy holds" in out
    lines = (cluster.directory / "calls").read_text().splitlines()
    started = cluster.calls("start")
    assert len(started) == len(set(started)) == 11
    assert [line.split()[0] for line in lines[:11]] == ["start"] * 11
    assert [line.split()[1] for line in out.splitlines() if line.startswith("ok ")] == [
        f"{name}:" for name in started
    ]
    assert sorted(cluster.calls("delete")) == sorted(started)


@pytest.mark.parametrize(
    "seen", [["Succeeded", "amp-pii-service.amp.svc:8080=closed"], ["Failed", "Traceback"]]
)
def test_a_wrong_network_or_a_failed_pod_fails_the_script_by_name(
    cluster: Cluster, right: Network, seen: list[str]
) -> None:
    code, out, err = cluster.check({**right, "probe-run-pod": seen})

    assert code == 1
    assert [line.split()[1] for line in err.splitlines() if line.startswith("FAIL ")] == [
        "probe-run-pod:"
    ]
    assert f"got      {seen[1]} (pod {seen[0]})" in err
    assert "FAILED: 1 probe(s)" in err
    # The others are read all the same, and none is left behind.
    assert out.count("ok    ") == 10
    assert sorted(cluster.calls("delete")) == sorted(cluster.calls("start"))


def test_a_failed_pod_fails_the_script_whatever_it_said(cluster: Cluster, right: Network) -> None:
    [_, expected] = right["probe-run-pod"]

    code, _, err = cluster.check({**right, "probe-run-pod": ["Failed", expected]})

    assert code == 1
    assert f"got      {expected} (pod Failed)" in err


def test_a_script_that_stops_early_leaves_no_probe_behind(cluster: Cluster, right: Network) -> None:
    # The stand-in cannot read this entry and exits with an error, on the first pod.
    code, out, _ = cluster.check({**right, "probe-run-pod": []})

    assert code != 0
    assert "ok " not in out
    assert sorted(cluster.calls("delete")) == sorted(cluster.calls("start"))


def test_a_pod_that_never_ends_fails_the_script_by_name(cluster: Cluster, right: Network) -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "SECONDS + 180" in script
    # Not to wait three minutes here.
    script = script.replace("SECONDS + 180", "SECONDS + 1")

    code, out, err = cluster.check({**right, "probe-run-pod": ["Running", ""]}, script)

    assert code == 1
    assert "FAIL  probe-run-pod: " in err
    assert "(pod Running)" in err
    assert out.count("ok    ") == 10
    assert "probe-run-pod" in cluster.calls("delete")
