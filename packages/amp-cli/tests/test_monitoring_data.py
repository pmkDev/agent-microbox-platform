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
    mc = arguments[arguments.index("mc") + 1 :]
    MINIO = " ".join(mc[:3] if mc[0] == "ilm" else mc[:2] if mc[0] == "quota" else mc[:1])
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
    case ["get", "persistentvolumeclaims", *_] if "creationTimestamp" in arguments[-1]:
        done("".join(f"{created}\n" for created in state["claimed"]))
    case ["get", "persistentvolumeclaims", *_]:
        done("".join(f"persistentvolumeclaim/{claim}\n" for claim in state["claims"]))
    case ["get", "pods", *_]:
        done("".join(f"{created} {going}\n" for created, going in state["pods"]))
    case ["rollout", "restart", *_]:
        state["pods"] = [["2026-12-23T12:00:00Z", ""]]
        done()
    case ["rollout", "status", *_]:
        failing = state.get("rollouts_fail", 0)
        state["rollouts_fail"] = max(failing - 1, 0)
        done(status=1 if failing else 0)
    case ["exec", *_, "deploy/amp-langfuse-clickhouse", "--", "clickhouse-client", _, query]:
        if query.startswith("SELECT"):
            done("".join(f"{t}\t{c}\t{e}\n" for t, (c, e) in state["tables"].items()))
        table, column = query.split("`")[1], query.split("`")[3]
        days = query.split("INTERVAL ")[1].split()[0]
        state["tables"][table][1] = (
            f"MergeTree ORDER BY id TTL toDateTime({column}) + toIntervalDay({days})"
        )
        done()
    case ["exec", *_] if MINIO == "ls":
        done(status=0 if state["bucket"] else 1)
    case ["exec", *_] if MINIO == "mb":
        state["bucket"] = True
        done()
    case ["exec", *_] if not state.get("bucket", True):
        sys.stderr.write("mc: <ERROR> The specified bucket does not exist.\n")
        done(status=1)
    case ["exec", *_] if MINIO == "quota info":
        configured = {"quota": state["quota"], "type": "hard"} if state.get("quota") else {}
        done(json.dumps({"status": "success", "bucket": "langfuse", **configured}, indent=1) + "\n")
    case ["exec", *_, "--size", size] if MINIO == "quota set":
        state["quota"] = int(size.removesuffix("GiB")) * 2**30
        done()
    case ["exec", *_] if MINIO == "ilm rule export":
        done(state["lifecycle"], 0 if state["lifecycle"] else 1)
    case ["exec", *_, "--expire-days", days, "local/langfuse"] if MINIO == "ilm rule add":
        # mc prints a configuration indented, with the ID it gave the rule.
        rules = json.loads(state["lifecycle"] or '{"Rules": []}')["Rules"]
        rules.append({"Expiration": {"Days": int(days)}, "ID": "made-by-mc", "Status": "Enabled"})
        state["lifecycle"] = json.dumps({"Rules": rules}, indent=1)
        done()
    case ["exec", *_] if MINIO == "ilm rule remove":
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
        if state["volumes"][0] is None:
            sys.stderr.write("The connection to the server was refused\n")
            done(status=1)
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
        defaults: dict[str, Any] = {"calls": [], "secrets": [], "claims": [], "bucket": True}
        self.state.write_text(json.dumps({**defaults, **state}))
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.bin / "k3s").write_text(f"#!{sys.executable}\n{K3S}")
        (self.bin / "k3s").chmod(0o755)
        self.home = tmp_path / "amp-state"

    def run(self, *command: str, **variables: str) -> subprocess.CompletedProcess[str]:
        environment = {
            **{k: v for k, v in os.environ.items() if k != "AMP_TRACE_RETENTION_DAYS"},
            **variables,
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


#: Langfuse's tables as ClickHouse reports them: the column that dates a row, and the
#: table's engine clause (``system.tables.engine_full``). ``observations_batch_staging``
#: comes with a TTL of its own.
STAGING = "MergeTree ORDER BY id TTL s3_first_seen_timestamp + toIntervalHour(12)"
TABLES = {
    "events_full": ["start_time", "ReplacingMergeTree(event_ts) ORDER BY id"],
    "scores": ["timestamp", "ReplacingMergeTree(event_ts) ORDER BY id"],
    "observations_batch_staging": ["start_time", STAGING],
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
    assert second.stdout.count("[already done]") == 3
    assert len(alterations(cluster)) == 2
    assert rules(cluster) == [("Enabled", 90)]


def test_setup_replaces_an_expiry_of_another_age(tmp_path: Path) -> None:
    lifecycle = '{"Rules": [{"Expiration": {"Days": 900}, "ID": "old", "Status": "Enabled"}]}'
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle=lifecycle)

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode == 0, done.stderr
    assert rules(cluster) == [("Enabled", 90)]


def test_setup_says_which_table_it_cannot_bound(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables={"ledger": ["-", "MergeTree ORDER BY id"]}, lifecycle="")

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode == 0, done.stderr
    assert "ledger" in done.stderr
    assert alterations(cluster) == []


def test_setup_fails_when_langfuse_has_no_tables_to_bound(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables={}, lifecycle="")

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode != 0
    assert "no table" in done.stderr


@pytest.mark.parametrize(
    ("engine", "altered"),
    [
        ("MergeTree ORDER BY id", True),
        # ./setup's own TTL of another age: the days were changed since.
        ("MergeTree ORDER BY id TTL toDateTime(start_time) + toIntervalDay(30)", True),
        ("MergeTree ORDER BY id TTL toDateTime(start_time) + toIntervalDay(900)", True),
        ("MergeTree ORDER BY id TTL toDateTime(start_time) + toIntervalDay(90)", False),
        (
            "MergeTree ORDER BY id TTL toDateTime(start_time) + toIntervalDay(90) SETTINGS a=1",
            False,
        ),
        # A TTL Langfuse's migrations set stays.
        (STAGING, False),
        ("MergeTree ORDER BY id TTL expires_at", False),
    ],
)
def test_setup_changes_only_a_missing_ttl_or_its_own_of_other_days(
    tmp_path: Path, engine: str, altered: bool
) -> None:
    cluster = Cluster(tmp_path, tables={"events_full": ["start_time", engine]}, lifecycle="")

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode == 0, done.stderr
    assert bool(alterations(cluster)) is altered


def test_the_operator_can_shorten_the_retention(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle="")

    done = cluster.run("amp_monitoring_retention", AMP_TRACE_RETENTION_DAYS="14")

    assert done.returncode == 0, done.stderr
    assert all("INTERVAL 14 DAY" in alteration for alteration in alterations(cluster))
    assert rules(cluster) == [("Enabled", 14)]


@pytest.mark.parametrize("days", ["0", "-1", "a week", "7d"])
def test_setup_refuses_a_retention_that_is_no_number_of_days(tmp_path: Path, days: str) -> None:
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle="")

    done = cluster.run("amp_monitoring_retention", AMP_TRACE_RETENTION_DAYS=days)

    assert done.returncode != 0
    assert "AMP_TRACE_RETENTION_DAYS" in done.stderr
    assert cluster.read("calls") == []


def test_setup_puts_a_hard_quota_on_the_bucket_once(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle="")

    first = cluster.run("amp_monitoring_retention")

    assert first.returncode == 0, first.stderr
    assert cluster.read("quota") == 5 * 2**30

    second = cluster.run("amp_monitoring_retention")

    assert second.returncode == 0, second.stderr
    assert "[done]" not in second.stdout
    assert sum("set" in call and "quota" in call for call in cluster.read("calls")) == 1


def test_setup_creates_the_bucket_a_new_volume_lacks(tmp_path: Path) -> None:
    # The chart's bucket-init Job can run against the pod that is about to be replaced.
    cluster = Cluster(tmp_path, tables=TABLES, lifecycle="", bucket=False)

    done = cluster.run("amp_monitoring_retention")

    assert done.returncode == 0, done.stderr
    assert cluster.read("bucket")
    assert rules(cluster) == [("Enabled", 90)]


#: An installation from before the volumes: Langfuse's pods are days older than the claims
#: this run's helmfile apply made.
OLD_PODS = [["2026-12-20T08:00:00Z", ""], ["2026-12-20T08:00:05Z", ""]]
CLAIMED = ["2026-12-23T11:00:00Z", "2026-12-23T11:00:40Z", "2026-12-23T11:00:41Z"]


def restarts(cluster: Cluster) -> list[list[str]]:
    return [c for c in cluster.read("calls") if c[:2] == ["rollout", "restart"]]


def waits(cluster: Cluster) -> list[str]:
    return [c[-2] for c in cluster.read("calls") if c[:2] == ["rollout", "status"]]


def test_setup_restarts_a_langfuse_that_never_saw_its_stores_volumes(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, pods=OLD_PODS, claimed=CLAIMED)

    done = cluster.run("amp_monitoring_start_langfuse")

    assert done.returncode == 0, done.stderr
    assert "[done]" in done.stdout
    # An evicted pod stays listed and would have it restarted on every run.
    [looked] = [c for c in cluster.read("calls") if c[:2] == ["get", "pods"]]
    assert looked[looked.index("--field-selector") + 1] == "status.phase=Running"
    assert [c[-2:] for c in restarts(cluster)] == [
        ["deployment/amp-langfuse-web", "deployment/amp-langfuse-worker"]
    ]
    assert waits(cluster) == ["deployment/amp-langfuse-web", "deployment/amp-langfuse-worker"]


@pytest.mark.parametrize(
    "pods",
    [
        [["2026-12-23T11:01:00Z", ""]],
        # An old pod on its way out says nothing about what runs.
        [["2026-12-23T11:01:00Z", ""], ["2026-12-20T08:00:00Z", "2026-12-23T11:01:10Z"]],
    ],
)
def test_setup_leaves_a_langfuse_started_on_its_volumes(
    tmp_path: Path, pods: list[list[str]]
) -> None:
    cluster = Cluster(tmp_path, pods=pods, claimed=CLAIMED)

    done = cluster.run("amp_monitoring_start_langfuse")

    assert done.returncode == 0, done.stderr
    assert "[already done]" in done.stdout
    assert restarts(cluster) == []
    # Still waited for: its tables exist once it is ready.
    assert len(waits(cluster)) == 2


def test_a_rerun_after_langfuse_did_not_come_up_waits_for_it_again(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, pods=OLD_PODS, claimed=CLAIMED, rollouts_fail=1)

    first = cluster.run("amp_monitoring_start_langfuse")

    assert first.returncode != 0
    assert "logs" in first.stderr

    second = cluster.run("amp_monitoring_start_langfuse")

    assert second.returncode == 0, second.stderr
    assert len(restarts(cluster)) == 1


def test_setup_starts_langfuse_before_it_bounds_its_tables() -> None:
    steps = (ROOT / "setup").read_text()

    assert (
        steps.index("\n  amp_monitoring_replace_ephemeral\n")
        < steps.index('helmfile "${helmfile_args[@]}" "$command"')
        < steps.index("\n  amp_monitoring_start_langfuse\n")
        < steps.index("\n  amp_monitoring_retention\n")
    )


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

    assert (done.returncode, done.stdout) == (0, "persistent volume pvc-1\n"), done.stderr


def test_teardown_says_that_it_could_not_look_for_volumes(tmp_path: Path) -> None:
    cluster = Cluster(tmp_path, volumes=[None])

    done = cluster.run("amp_volumes_left")

    assert done.returncode == 0, done.stderr
    assert "could not be listed" in done.stdout
