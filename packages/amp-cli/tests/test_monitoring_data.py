"""What ``./setup`` and ``./teardown`` do for the data monitoring keeps on volumes (ticket
#61; ``deploy/monitoring.sh``, ``deploy/lib.sh``), with a stand-in for ``k3s``."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]

#: A stand-in ``k3s kubectl`` for one cluster, described by $STUB_STATE and changed by the
#: calls that would change the cluster; every call is logged to it too.
K3S = r"""
import json, os, sys
path = os.environ["STUB_STATE"]
state = json.load(open(path))
arguments = sys.argv[2:]
state["calls"].append(arguments)
def done(output="", status=0):
    json.dump(state, open(path, "w"))
    sys.stdout.write(output)
    sys.exit(status)
MINIO = None
if "deploy/amp-langfuse-minio" in arguments:
    MINIO = arguments[arguments.index("ilm") + 2]
match arguments:
    case ["get", "secret", "--namespace", namespace, name, *_]:
        done(status=0 if f"{namespace}/{name}" in state["secrets"] else 1)
    case ["create" | "replace", "--filename", "-"]:
        fields = dict(
            line.strip().split(": ", 1)
            for line in sys.stdin.read().splitlines()
            if line.startswith("  name")
        )
        state["secrets"].append(f"{fields['namespace']}/{fields['name']}")
        done()
    case ["get", "persistentvolumeclaims", *_]:
        done("".join(f"persistentvolumeclaim/{claim}\n" for claim in state["claims"]))
    case ["exec", *_, "deploy/amp-langfuse-clickhouse", "--", "clickhouse-client", _, query]:
        if query.startswith("SELECT"):
            done("".join(f"{t}\t{c}\t{int(b)}\n" for t, (c, b) in state["tables"].items()))
        state["tables"][query.split("`")[1]][1] = True
        done()
    case ["exec", *_] if MINIO == "export":
        done(state["lifecycle"], 0 if state["lifecycle"] else 1)
    case ["exec", *_, "--expire-days", days, "local/langfuse"] if MINIO == "add":
        # mc prints a configuration indented, with the ID it gave the rule.
        rules = json.loads(state["lifecycle"] or '{"Rules": []}')["Rules"]
        rules.append({"Expiration": {"Days": int(days)}, "ID": "made-by-mc", "Status": "Enabled"})
        state["lifecycle"] = json.dumps({"Rules": rules}, indent=1)
        done()
    case ["exec", *_] if MINIO == "remove":
        state["lifecycle"] = ""
        done()
    case ["get", "statefulset" | "deployment" as kind, "--namespace", _, name, *_]:
        # The jsonpath's answer: nothing when there is no such workload.
        done(state["workloads"].get(f"{kind}/{name}", ""))
    case ["delete", "statefulset" | "deployment" as kind, "--namespace", _, name, *_]:
        del state["workloads"][f"{kind}/{name}"]
        done()
    case ["get", "persistentvolumes", *_]:
        # Each look takes the next listing; the last one stays.
        listing = state["volumes"].pop(0) if len(state["volumes"]) > 1 else state["volumes"][0]
        done("".join(f"{volume} {namespace}\n" for volume, namespace in listing))
    case _:
        sys.exit(f"the stand-in does not know: {arguments}")
"""

SCRIPT = """
set -euo pipefail
AMP_ROOT=$1; shift
. "$AMP_ROOT/deploy/lib.sh"
. "$AMP_ROOT/deploy/monitoring.sh"
sleep() { :; }
"$@"
"""


class Cluster:
    """The stand-in's cluster and the functions of ``./setup`` run against it."""

    def __init__(self, tmp_path: Path, **state: Any) -> None:
        self.state = tmp_path / "cluster.json"
        self.state.write_text(json.dumps({"calls": [], "secrets": [], "claims": [], **state}))
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "k3s").write_text(f"#!{sys.executable}\n{K3S}")
        (self.bin / "k3s").chmod(0o755)
        self.home = tmp_path / "amp-state"

    def run(self, *command: str) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "AMP_STATE_DIR": str(self.home),
            "STUB_STATE": str(self.state),
            "AMP_NON_INTERACTIVE": "1",
        }
        return subprocess.run(  # noqa: S603
            ["/bin/bash", "-c", SCRIPT, "setup", str(ROOT), *command],
            env=environment, capture_output=True, text=True, check=False,
        )  # fmt: skip

    def read(self, key: str) -> Any:
        return json.loads(self.state.read_text())[key]


@pytest.mark.parametrize(
    ("claim", "secret"),
    [
        ("data-amp-langfuse-postgres-0", "amp-monitoring/amp-langfuse"),
        ("amp-langfuse-clickhouse", "amp-monitoring/amp-langfuse"),
        ("amp-langfuse-minio", "amp-monitoring/amp-langfuse"),
        ("amp-grafana", "amp-monitoring/amp-grafana-admin"),
    ],
)
def test_setup_makes_no_new_credentials_for_data_it_would_not_open(
    tmp_path: Path, claim: str, secret: str
) -> None:
    kept = {"amp-monitoring/amp-langfuse", "amp-monitoring/amp-grafana-admin"} - {secret}
    cluster = Cluster(tmp_path, secrets=sorted(kept), claims=[claim])

    done = cluster.run("amp_monitoring_secrets")

    assert done.returncode != 0
    assert secret in done.stderr
    assert "./teardown" in done.stderr
    assert secret not in cluster.read("secrets")


def test_setup_makes_the_credentials_of_a_new_installation(tmp_path: Path) -> None:
    # Prometheus's volume opens without either Secret.
    cluster = Cluster(tmp_path, claims=["prometheus-amp-prom-db-prometheus-amp-prom-0"])

    done = cluster.run("amp_monitoring_secrets")

    assert done.returncode == 0, done.stderr
    assert {"amp-monitoring/amp-langfuse", "amp-monitoring/amp-grafana-admin"} <= set(
        cluster.read("secrets")
    )


#: Langfuse's tables as ClickHouse reports them: the column that dates a row, and whether
#: the table already has a TTL. ``observations_batch_staging`` comes with its own.
TABLES = {
    "events_full": ["start_time", False],
    "scores": ["timestamp", False],
    "observations_batch_staging": ["start_time", True],
}


def alterations(cluster: Cluster) -> list[str]:
    return [c[-1] for c in cluster.read("calls") if c[-1].startswith("ALTER")]


def rules(cluster: Cluster) -> list[tuple[str, int]]:
    return [
        (rule["Status"], rule["Expiration"]["Days"])
        for rule in json.loads(cluster.read("lifecycle"))["Rules"]
    ]


def test_setup_bounds_the_age_of_langfuses_data_once(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle="")

    first = cluster.run("amp_monitoring_retention")

    assert first.returncode == 0, first.stderr
    assert "[done]" in first.stdout
    assert alterations(cluster) == [
        "ALTER TABLE default.`events_full` MODIFY TTL toDateTime(`start_time`) + INTERVAL 90 DAY",
        "ALTER TABLE default.`scores` MODIFY TTL toDateTime(`timestamp`) + INTERVAL 90 DAY",
    ]
    assert rules(cluster) == [("Enabled", 90)]

    second = cluster.run("amp_monitoring_retention")

    assert second.returncode == 0, second.stderr
    assert "[done]" not in second.stdout
    assert second.stdout.count("[already done]") == 2
    assert len(alterations(cluster)) == 2
    assert rules(cluster) == [("Enabled", 90)]


def test_setup_replaces_an_expiry_of_another_age(tmp_path: Path) -> None:
    lifecycle = '{"Rules": [{"Expiration": {"Days": 900}, "ID": "old", "Status": "Enabled"}]}'
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle=lifecycle)

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode == 0, done.stderr
    assert rules(cluster) == [("Enabled", 90)]


def test_setup_says_which_table_it_cannot_bound(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables={"ledger": ["-", False]}, lifecycle="")

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode == 0, done.stderr
    assert "ledger" in done.stderr
    assert alterations(cluster) == []


def test_setup_fails_when_langfuse_has_no_tables_to_bound(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables={}, lifecycle="")

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode != 0
    assert "no table" in done.stderr


POSTGRES, GRAFANA = "statefulset/amp-langfuse-postgres", "deployment/amp-grafana"


@pytest.mark.parametrize(
    ("workloads", "left"),
    [
        # An installation from before the volumes: Kubernetes can change neither in place.
        (
            {POSTGRES: "amp-langfuse-postgres ", GRAFANA: "amp-grafana RollingUpdate"},
            set[str](),
        ),
        (
            {POSTGRES: "amp-langfuse-postgres data", GRAFANA: "amp-grafana Recreate"},
            {POSTGRES, GRAFANA},
        ),
        ({}, set[str]()),
    ],
)
def test_setup_replaces_only_the_workloads_without_volumes(
    tmp_path: Path, workloads: dict[str, str], left: set[str]
) -> None:
    cluster = Cluster(tmp_path, workloads=workloads)

    done = cluster.run("amp_monitoring_replace_ephemeral")

    assert done.returncode == 0, done.stderr
    assert set(cluster.read("workloads")) == left


def test_teardown_waits_for_the_volumes_of_amps_namespaces_to_go(tmp_path: Path) -> None:
    others = ["pvc-other", "default"]
    cluster = Cluster(
        tmp_path,
        volumes=[[["pvc-1", "amp-monitoring"], ["pvc-2", "amp"], others], [others]],
    )

    done = cluster.run("amp_volumes_left")

    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert len(cluster.read("calls")) == 2


def test_teardown_names_the_volumes_that_stay(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, volumes=[[["pvc-1", "amp-monitoring"], ["pvc-other", "default"]]])

    done = cluster.run("amp_volumes_left")

    assert (done.returncode, done.stdout) == (0, "pvc-1\n"), done.stderr
