"""Metrics and traces survive a restart (ticket #61): Prometheus, Grafana and Langfuse's
stores keep their data on volumes of the host, and what grows with use is bounded by age.
The restart itself is proven on a cluster, by ``.github/t2/check-persistence.sh``; here,
that each release asks for its volume. ClickHouse's chart is AMP's own and is rendered;
the other stores come from registries, so their values files are read."""

import importlib
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest
from amp_charts import Renderer, helm_binary, state_values

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

VALUES = Path(__file__).resolve().parents[3] / "deploy" / "values"
Manifest = dict[str, Any]


@pytest.fixture(scope="module")
def helm() -> Path:
    """The pinned helm. A test asks for it by this name, so that a box can leave the test out
    (``--leave-out=helm`` in .amp.toml)."""
    return helm_binary()


@pytest.fixture(scope="module")
def clickhouse() -> list[Manifest]:
    platform = Renderer(
        helm_binary(),
        state_values(
            {
                "images": {"tag": "src-test"},
                "kubeApiServer": {"endpoints": [{"address": "10.0.0.4", "port": 6443}]},
            }
        ),
    ).platform()
    return [
        m
        for m in platform
        if m["metadata"].get("labels", {}).get("app.kubernetes.io/name") == "clickhouse"
    ]


def kind(manifests: list[Manifest], name: str) -> Manifest:
    [found] = [m for m in manifests if m["kind"] == name]
    return found


def values(release: str) -> dict[str, Any]:
    return yaml.safe_load((VALUES / f"{release}.yaml").read_text(encoding="utf-8"))


def test_clickhouse_keeps_its_data_on_a_volume(clickhouse: list[Manifest]) -> None:
    claim = kind(clickhouse, "PersistentVolumeClaim")
    pod = kind(clickhouse, "Deployment")["spec"]["template"]["spec"]
    [data] = [volume for volume in pod["volumes"] if volume["name"] == "data"]

    assert data == {
        "name": "data",
        "persistentVolumeClaim": {"claimName": claim["metadata"]["name"]},
    }
    assert claim["spec"]["resources"]["requests"]["storage"] == "10Gi"


def test_clickhouse_refuses_rows_on_a_nearly_full_disk(clickhouse: list[Manifest]) -> None:
    config = ElementTree.fromstring(  # noqa: S314 - the chart's own file
        kind(clickhouse, "ConfigMap")["data"]["amp.xml"]
    )

    # Above k3s's own eviction threshold (5 % free), on any size of disk.
    assert config.findtext("merge_tree/min_free_disk_ratio_to_perform_insert") == "0.1"


def test_clickhouse_listens_outside_its_pod(clickhouse: list[Manifest]) -> None:
    config = ElementTree.fromstring(  # noqa: S314 - the chart's own file
        kind(clickhouse, "ConfigMap")["data"]["amp.xml"]
    )

    # Without it the server answers on localhost only: config.xml says so, and since 26.12
    # the image lifts that in its entrypoint, which the chart does not run.
    assert [host.text for host in config.findall("listen_host")] == ["::", "0.0.0.0"]  # noqa: S104
    # A node without IPv6 is no reason to stop.
    assert config.findtext("listen_try") == "1"


def test_minios_quota_is_the_size_of_its_claim() -> None:
    script = (VALUES.parent / "monitoring.sh").read_text(encoding="utf-8")

    size = values("langfuse-minio")["persistence"]["size"]

    assert f"AMP_MINIO_QUOTA_GIB={size.removesuffix('Gi')}\n" in script


def test_clickhouses_own_logs_do_not_grow_without_bound(clickhouse: list[Manifest]) -> None:
    config = ElementTree.fromstring(  # noqa: S314 - the chart's own file
        kind(clickhouse, "ConfigMap")["data"]["amp.xml"]
    )
    query_log = config.find("query_log")
    assert query_log is not None
    assert query_log.findtext("ttl") == "event_date + INTERVAL 7 DAY DELETE"
    # Every other system log table ClickHouse 26.8's own config.xml turns on is removed.
    for table in (
        "aggregated_zookeeper_log", "asynchronous_insert_log", "asynchronous_metric_log",
        "background_schedule_pool_log", "backup_log", "blob_storage_log", "crash_log",
        "delta_lake_metadata_log", "error_log", "iceberg_metadata_log",
        "instrumentation_trace_log", "latency_log", "metric_log", "opentelemetry_span_log",
        "part_log", "processors_profile_log", "query_metric_log", "query_thread_log",
        "query_views_log", "s3queue_log", "session_log", "text_log", "trace_log",
        "zookeeper_connection_log",
    ):  # fmt: skip
        removed = config.find(table)
        assert removed is not None, table
        assert removed.get("remove") == "remove", table


@pytest.mark.parametrize(
    ("release", "size"), [("langfuse-postgres", "2Gi"), ("langfuse-minio", "5Gi")]
)
def test_langfuses_stores_keep_their_data_on_volumes(release: str, size: str) -> None:
    persistence = values(release)["persistence"]

    assert persistence["enabled"] is True
    assert persistence["size"] == size


def test_prometheus_keeps_its_data_on_a_volume_bounded_by_age_and_size() -> None:
    prometheus = values("prometheus-stack")["prometheus"]["prometheusSpec"]

    claim = prometheus["storageSpec"]["volumeClaimTemplate"]["spec"]
    assert claim["resources"]["requests"]["storage"] == "2Gi"
    assert prometheus["retention"] == "7d"
    assert prometheus["retentionSize"] == "1GB"


def test_grafana_keeps_its_database_on_a_volume_with_one_writer() -> None:
    grafana = values("prometheus-stack")["grafana"]

    assert grafana["persistence"]["enabled"] is True
    assert grafana["persistence"]["size"] == "1Gi"
    # The old pod lets go of the database before the new one opens it.
    assert grafana["deploymentStrategy"] == {"type": "Recreate"}
    # Its ownership fix runs as root, which the namespace's Pod Security level refuses.
    assert grafana["initChownData"] == {"enabled": False}


@pytest.mark.parametrize(
    ("state", "days"), [({}, "90"), ({"runStore": {"keepOutputsDays": 0}}, "0")]
)
def test_the_sandbox_service_is_told_how_long_to_keep_large_outputs(
    helm: Path, state: dict[str, Any], days: str
) -> None:
    """The 0 of ``./setup --keep-outputs forever`` must not turn into a default."""
    images: dict[str, Any] = {"images": {"tag": "src-test"}, "kubeApiServer": {"endpoints": []}}
    platform = Renderer(helm, state_values({**images, **state})).platform()
    [service] = [
        m
        for m in platform
        if (m["kind"], m["metadata"]["name"]) == ("Deployment", "amp-sandbox-service")
    ]

    [container] = service["spec"]["template"]["spec"]["containers"]

    assert f"--keep-outputs-days={days}" in container["args"]
