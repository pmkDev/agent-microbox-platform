"""The spec's NetworkPolicies, evaluated on the rendered charts (T1).

The same expectations as deploy/check-network-policies.sh, which probes them in a real
cluster (T2): here the charts are rendered as ./setup applies them and each connection
is decided by Kubernetes's rules. AMP's own pods are the rendered workloads, with every
label their charts give them; third-party pods (Redis, Postgres, the Prometheus stack,
Langfuse) wear the labels their charts give them, as the probe pods do.
"""

import tomllib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from amp_charts import Address, Pod, Policies, Renderer, helm_binary, state_values, workload_pods
from amp_charts.render import releases

API = Address("10.0.0.4")
API_PORT = 6443
OUTSIDE = Address("1.1.1.1")
OLLAMA = Address("10.42.0.1")


def pod(name: str, namespace: str, labels: dict[str, str]) -> Pod:
    return Pod(name, namespace, labels)


PII_REDIS = pod(
    "redis",
    "amp",
    {"app.kubernetes.io/instance": "amp-pii-redis", "app.kubernetes.io/name": "redis"},
)
RAG_POSTGRES = pod(
    "postgres",
    "amp",
    {"app.kubernetes.io/instance": "amp-rag-postgres", "app.kubernetes.io/name": "postgres"},
)
PROMETHEUS = pod("prometheus", "amp-monitoring", {"app.kubernetes.io/name": "prometheus"})
ALERTMANAGER = pod("alertmanager", "amp-monitoring", {"app.kubernetes.io/name": "alertmanager"})
GRAFANA = pod("grafana", "amp-monitoring", {"app.kubernetes.io/name": "grafana"})
LANGFUSE_WEB = pod(
    "langfuse-web",
    "amp-monitoring",
    {
        "app.kubernetes.io/name": "langfuse",
        "app.kubernetes.io/instance": "amp-langfuse",
        "app.kubernetes.io/component": "web",
    },
)
LF_POSTGRES = pod(
    "lf-postgres", "amp-monitoring", {"app.kubernetes.io/instance": "amp-langfuse-postgres"}
)
LF_REDIS = pod("lf-redis", "amp-monitoring", {"app.kubernetes.io/instance": "amp-langfuse-redis"})
LF_MINIO = pod("lf-minio", "amp-monitoring", {"app.kubernetes.io/instance": "amp-langfuse-minio"})
ALERT_RECEIVER = pod(
    "webhook-stub", "amp-monitoring", {"amp.pmkdev.github.io/alert-receiver": "true"}
)
STRANGER = pod("stranger", "amp", {"app.kubernetes.io/name": "stranger"})
RUNS_STRANGER = pod("runs-stranger", "amp-runs", {"app.kubernetes.io/component": "other"})
MONITORING_STRANGER = pod("stranger", "amp-monitoring", {"app.kubernetes.io/name": "stranger"})

Render = Callable[..., tuple[Policies, dict[str, Pod]]]


@pytest.fixture(scope="session")
def helm() -> Path:
    """The pinned helm (``AMP_HELM``, setup's, or downloaded and checked); never skipped."""
    return helm_binary()


@pytest.fixture(scope="session")
def render(helm: Path) -> Render:
    cache: dict[str, tuple[Policies, dict[str, Pod]]] = {}

    def rendered(**overrides: Any) -> tuple[Policies, dict[str, Pod]]:
        values = {
            "images": {"tag": "src-test"},
            "kubeApiServer": {"endpoints": [{"address": API.ip, "port": API_PORT}]},
            **overrides,
        }
        key = repr(sorted(values.items()))
        if key not in cache:
            manifests = Renderer(helm, state_values(values)).platform()
            cache[key] = (Policies(manifests), workload_pods(manifests))
        return cache[key]

    return rendered


Expectations = list[tuple[Pod | Address, int, bool]]


def check(policies: Policies, source: Pod, expected: Expectations) -> None:
    got = [(dst, port, policies.connects(source, dst, port)) for dst, port, _ in expected]
    assert got == expected


def test_a_run_pod_reaches_the_pii_service_only(render: Render) -> None:
    policies, pods = render()
    check(
        policies,
        pods["amp-smoke-pii-round-trip"],
        [
            (pods["amp-pii-service"], 8080, True),
            (pods["amp-key-proxy"], 8080, False),
            (pods["amp-mock-model"], 8080, False),
            (PII_REDIS, 6379, False),
            (RAG_POSTGRES, 5432, False),
            (OUTSIDE, 443, False),
        ],
    )
    check(policies, RUNS_STRANGER, [(pods["amp-pii-service"], 8080, False)])


def test_the_pii_service_reaches_the_key_proxy_its_redis_the_api_server_and_langfuse(
    render: Render,
) -> None:
    policies, pods = render()
    check(
        policies,
        pods["amp-pii-service"],
        [
            (pods["amp-key-proxy"], 8080, True),
            (PII_REDIS, 6379, True),
            (API, API_PORT, True),
            (LANGFUSE_WEB, 3000, True),
            (LF_POSTGRES, 5432, False),
            (pods["amp-sandbox-service"], 8080, False),
            (pods["amp-mock-model"], 8080, False),
            (OUTSIDE, 443, False),
        ],
    )


def test_the_sandbox_service_reaches_the_pii_service_only(render: Render) -> None:
    """With the fake backend. What a real one needs on top is with that backend's charts."""
    policies, pods = render()
    check(
        policies,
        pods["amp-sandbox-service"],
        [
            (pods["amp-pii-service"], 8080, True),
            (pods["amp-pii-service"], 9090, False),
            (PII_REDIS, 6379, False),
            (pods["amp-key-proxy"], 8080, False),
            (LANGFUSE_WEB, 3000, False),
            (API, API_PORT, False),
            (OUTSIDE, 443, False),
        ],
    )


def test_the_key_proxy_reaches_its_upstream_only(render: Render) -> None:
    policies, pods = render()
    check(
        policies,
        pods["amp-key-proxy"],
        [
            (pods["amp-mock-model"], 8080, True),
            (pods["amp-pii-service"], 8080, False),
            (PII_REDIS, 6379, False),
            (API, API_PORT, False),
            (OUTSIDE, 443, False),
        ],
    )


def test_with_ollama_the_key_proxy_reaches_ollama_and_nothing_else_does(render: Render) -> None:
    policies, pods = render(
        upstream={"name": "ollama", "ollama": {"address": OLLAMA.ip, "port": 11434, "model": "m"}}
    )
    check(
        policies,
        pods["amp-key-proxy"],
        [(OLLAMA, 11434, True), (pods["amp-mock-model"], 8080, False), (OUTSIDE, 443, False)],
    )
    for other in ("amp-pii-service", "amp-rag-agent", "amp-smoke-pii-round-trip"):
        assert not policies.connects(pods[other], OLLAMA, 11434)
    assert not policies.connects(STRANGER, OLLAMA, 11434)


def test_the_rag_agent_reaches_the_pii_service_its_postgres_and_langfuse(render: Render) -> None:
    policies, pods = render()
    check(
        policies,
        pods["amp-rag-agent"],
        [
            (pods["amp-pii-service"], 8080, True),
            (RAG_POSTGRES, 5432, True),
            (LANGFUSE_WEB, 3000, True),
            (pods["amp-key-proxy"], 8080, False),
            (pods["amp-mock-model"], 8080, False),
            (PII_REDIS, 6379, False),
            (LF_POSTGRES, 5432, False),
            (PROMETHEUS, 9090, False),
            (OUTSIDE, 443, False),
        ],
    )


def test_without_monitoring_nothing_reaches_langfuse(render: Render) -> None:
    policies, pods = render(monitoring={"enabled": False})
    assert not policies.connects(pods["amp-rag-agent"], LANGFUSE_WEB, 3000)
    assert not policies.connects(pods["amp-pii-service"], LANGFUSE_WEB, 3000)
    assert policies.connects(pods["amp-rag-agent"], pods["amp-pii-service"], 8080)


def test_a_stranger_reaches_nothing(render: Render) -> None:
    policies, pods = render()
    for source in (STRANGER, MONITORING_STRANGER):
        check(
            policies,
            source,
            [
                (pods["amp-pii-service"], 8080, False),
                (pods["amp-pii-service"], 9090, False),
                (pods["amp-key-proxy"], 8080, False),
                (pods["amp-mock-model"], 8080, False),
                (PII_REDIS, 6379, False),
                (RAG_POSTGRES, 5432, False),
                (LANGFUSE_WEB, 3000, False),
                (LF_POSTGRES, 5432, False),
                (PROMETHEUS, 9090, False),
                (ALERTMANAGER, 9093, False),
                (API, API_PORT, False),
                (OUTSIDE, 443, False),
            ],
        )


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param({"sandbox": {"backend": "fake"}}, id="fake"),
        pytest.param(
            {
                "sandbox": {
                    "backend": "container",
                    "workerAddress": OLLAMA.ip,  # the same bridge address of the node
                    "workerTokenDigest": "0123456789abcdef",
                }
            },
            id="lite",
        ),
        pytest.param(
            {"sandbox": {"backend": "microvm"}, "microvm": {"enabled": True, "kvmGroup": 993}},
            id="full",
        ),
    ],
)
def test_the_run_interface_is_reachable_from_the_local_machine_only(
    helm: Path, mode: dict[str, Any]
) -> None:
    """No login guards it (docs/run-interface.md): only a port-forward, which does not pass
    through NetworkPolicies, may reach it. A run pod that could would start runs itself."""
    values: dict[str, Any] = {
        "images": {"tag": "src-test"},
        "kubeApiServer": {"endpoints": [{"address": API.ip, "port": API_PORT}]},
        **mode,
    }
    manifests = Renderer(helm, state_values(values)).platform()
    policies, pods = Policies(manifests), workload_pods(manifests)
    service = pods["amp-sandbox-service"]

    run_pod = pod("run", "amp-runs", {"app.kubernetes.io/component": "run"})
    for source in (*pods.values(), run_pod, STRANGER, RUNS_STRANGER, PROMETHEUS, OUTSIDE, OLLAMA):
        assert not policies.ingress_allows(source, service, 8080), source

    [exposed] = [
        m["spec"]
        for m in manifests
        if m["kind"] == "Service" and m["metadata"]["name"] == "amp-sandbox-service"
    ]
    assert exposed.get("type", "ClusterIP") == "ClusterIP"
    assert "externalIPs" not in exposed
    assert not [m for m in manifests if m["kind"] in ("Ingress", "IngressRoute", "HTTPRoute")]
    [deployment] = [
        m["spec"]["template"]["spec"]
        for m in manifests
        if m["kind"] == "Deployment" and m["metadata"]["name"] == "amp-sandbox-service"
    ]
    assert not deployment.get("hostNetwork")
    assert not [p for c in deployment["containers"] for p in c.get("ports", []) if "hostPort" in p]


def test_prometheus_scrapes_the_metrics_ports_and_reaches_alertmanager(render: Render) -> None:
    policies, pods = render()
    check(
        policies,
        PROMETHEUS,
        [
            (pods["amp-pii-service"], 9090, True),
            (pods["amp-exporter"], 9464, True),
            (pods["amp-rag-agent"], 9090, True),
            (ALERTMANAGER, 9093, True),
            (API, API_PORT, True),
            (pods["amp-pii-service"], 8080, False),
            (pods["amp-key-proxy"], 8080, False),
            (LF_POSTGRES, 5432, False),
            (OUTSIDE, 443, False),
        ],
    )


def test_prometheus_egress_goes_only_to_metrics_targets_on_their_metrics_port(
    render: Render,
) -> None:
    policies, pods = render()
    # Not only closed by the other side's ingress: Prometheus's own egress refuses them.
    for target, port in [
        (pods["amp-key-proxy"], 9090),
        (pods["amp-mock-model"], 9090),
        (pods["amp-sandbox-service"], 9464),
        (pods["amp-pii-service"], 9464),
        (pods["amp-exporter"], 9090),
        (PII_REDIS, 9090),
        (STRANGER, 9464),
    ]:
        assert not policies.egress_allows(PROMETHEUS, target, port), (target.name, port)
    for target, port in [
        (pods["amp-pii-service"], 9090),
        (pods["amp-rag-agent"], 9090),
        (pods["amp-exporter"], 9464),
    ]:
        assert policies.egress_allows(PROMETHEUS, target, port), (target.name, port)


def test_alertmanager_reaches_public_https_and_local_receivers_on_their_port(
    render: Render,
) -> None:
    policies, pods = render()
    check(
        policies,
        ALERTMANAGER,
        [
            (OUTSIDE, 443, True),
            (ALERT_RECEIVER, 8080, True),
            (OUTSIDE, 80, False),
            (Address("10.43.0.10"), 443, False),
            (Address("192.168.1.10"), 443, False),
            (ALERT_RECEIVER, 9999, False),
            (LF_POSTGRES, 5432, False),
            (LF_REDIS, 6379, False),
            (PROMETHEUS, 9090, False),
            (pods["amp-pii-service"], 8080, False),
            (API, API_PORT, False),
        ],
    )


def test_langfuse_reaches_its_four_stores_only(render: Render) -> None:
    policies, pods = render()
    check(
        policies,
        LANGFUSE_WEB,
        [
            (LF_POSTGRES, 5432, True),
            (LF_REDIS, 6379, True),
            (pods["amp-langfuse-clickhouse"], 8123, True),
            (LF_MINIO, 9000, True),
            (pods["amp-pii-service"], 8080, False),
            (PROMETHEUS, 9090, False),
            (OUTSIDE, 443, False),
        ],
    )


def test_grafana_reads_prometheus_and_alertmanager_only(render: Render) -> None:
    policies, _ = render()
    check(
        policies,
        GRAFANA,
        [
            (PROMETHEUS, 9090, True),
            (ALERTMANAGER, 9093, True),
            (LANGFUSE_WEB, 3000, False),
            (LF_POSTGRES, 5432, False),
            (API, API_PORT, False),
            (OUTSIDE, 443, False),
        ],
    )


# deploy/upstream.sh claude (docs/real-claude.md) and the CI evidence workflow's real-model
# run (docs/ci-evidence.md) switch the key proxy to Anthropic after ./setup: the release
# rendered with that values file on top.
ANTHROPIC_VALUES = (
    Path(__file__).resolve().parents[3] / "deploy" / "values" / "key-proxy-anthropic.yaml"
)
PUBLIC_HTTPS = Address("160.79.104.10")
_API_STATE = {"kubeApiServer": {"endpoints": [{"address": API.ip, "port": API_PORT}]}}


def _with_anthropic(helm: Path) -> list[dict[str, Any]]:
    renderer = Renderer(helm, state_values({"images": {"tag": "src-test"}, **_API_STATE}))
    manifests: list[dict[str, Any]] = []
    for release in releases():
        if release.condition is not None:
            continue
        if release.name == "amp-key-proxy":
            release = replace(release, values=(*release.values, ANTHROPIC_VALUES))
        manifests += renderer.render(release)
    return manifests


def test_with_anthropic_the_key_proxy_reaches_public_https_and_nothing_else(helm: Path) -> None:
    manifests = _with_anthropic(helm)
    policies, pods = Policies(manifests), workload_pods(manifests)

    check(
        policies,
        pods["amp-key-proxy"],
        [
            (PUBLIC_HTTPS, 443, True),
            (PUBLIC_HTTPS, 80, False),
            (Address("169.254.169.254"), 443, False),
            (Address("10.43.0.1"), 443, False),
            (Address("192.168.1.1"), 443, False),
            (API, API_PORT, False),
            (pods["amp-mock-model"], 8080, False),
            (pods["amp-pii-service"], 8080, False),
            (PII_REDIS, 6379, False),
        ],
    )
    # Still only the PII service reaches it.
    assert policies.connects(pods["amp-pii-service"], pods["amp-key-proxy"], 8080)
    for other in ("amp-rag-agent", "amp-smoke-pii-round-trip", "amp-sandbox-service"):
        assert not policies.connects(pods[other], pods["amp-key-proxy"], 8080)
    # No other pod gains public HTTPS from it.
    assert not policies.connects(pods["amp-pii-service"], PUBLIC_HTTPS, 443)


def test_with_anthropic_the_key_proxy_sends_its_credential_as_a_bearer_token(helm: Path) -> None:
    [configmap] = [
        m
        for m in _with_anthropic(helm)
        if m["kind"] == "ConfigMap" and m["metadata"]["name"] == "amp-key-proxy"
    ]
    config = tomllib.loads(configmap["data"]["config.toml"])

    assert config["upstream"] == {
        "name": "anthropic",
        "url": "https://api.anthropic.com",
        "count_tokens": True,
    }
    assert config["credential"] == {
        "file": "/run/secrets/model-credential/credential",
        "header": "authorization",
    }
    assert config["kill_switch"] == {"file": "/run/amp/kill-switch/state"}
