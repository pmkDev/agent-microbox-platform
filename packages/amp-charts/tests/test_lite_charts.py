"""Lite mode's model path in the rendered charts (T1; ADR-0014).

In lite mode the container backend's Worker runs under ``wrangler dev`` on the node,
outside k3s, and calls the PII service as a run's forwarder does: at the Service's
ClusterIP from the node, so its connections come from the node's address on k3s's
pod-network bridge (cni0). The PII service admits exactly that address on its HTTP port,
takes the Worker's token from a Secret into its environment (never its command line), and
forwards to the key proxy, whose upstream is the mock or, with ``--upstream ollama``,
Ollama: the Worker's path does not depend on the upstream.
"""

from pathlib import Path
from typing import Any

import pytest
from amp_charts import Address, Policies, Renderer, helm_binary, state_values, workload_pods
from amp_rag_agent.app import HOSTS as RAG_AGENT_HOSTS
from amp_sandbox_service.interface import HOSTS

API = Address("10.0.0.4")
API_PORT = 6443
#: k3s's cni0 address on the node, where the Worker listens and connects from.
NODE_BRIDGE = Address("10.42.0.1")
#: A sandbox on Docker's default bridge (it never reaches the cluster: the host firewall
#: drops it before any policy, docs/limits.md; this is the policy's own answer).
SANDBOX = Address("172.17.0.3")
OLLAMA_PORT = 11434
DIGEST = "0123456789abcdef"
Manifest = dict[str, Any]


def values(**overrides: Any) -> dict[str, Any]:
    return {
        "images": {"tag": "src-test"},
        "kubeApiServer": {"endpoints": [{"address": API.ip, "port": API_PORT}]},
        **overrides,
    }


LITE = {"backend": "container", "workerAddress": NODE_BRIDGE.ip, "workerTokenDigest": DIGEST}


@pytest.fixture(scope="session")
def helm() -> Path:
    return helm_binary()


@pytest.fixture(scope="session")
def lite(helm: Path) -> list[Manifest]:
    return Renderer(helm, state_values(values(sandbox=LITE))).platform()


def find(manifests: list[Manifest], kind: str, name: str) -> Manifest:
    [found] = [m for m in manifests if m["kind"] == kind and m["metadata"]["name"] == name]
    return found


def test_in_lite_mode_the_worker_on_the_node_reaches_the_pii_service_and_nothing_else(
    lite: list[Manifest],
) -> None:
    policies, pods = Policies(lite), workload_pods(lite)
    assert policies.ingress_allows(NODE_BRIDGE, pods["amp-pii-service"], 8080)
    assert not policies.ingress_allows(NODE_BRIDGE, pods["amp-pii-service"], 9090)
    assert not policies.ingress_allows(SANDBOX, pods["amp-pii-service"], 8080)
    for other in ("amp-key-proxy", "amp-mock-model", "amp-rag-agent"):
        assert not policies.ingress_allows(NODE_BRIDGE, pods[other], 8080), other


def test_without_lite_mode_the_node_is_not_a_pii_service_caller(helm: Path) -> None:
    for sandbox in ({"backend": "fake"}, {"backend": "microvm"}):
        overrides: dict[str, Any] = {"sandbox": sandbox}
        if sandbox["backend"] == "microvm":
            overrides["microvm"] = {"enabled": True, "kvmGroup": 993}
        manifests = Renderer(helm, state_values(values(**overrides))).platform()
        policies, pods = Policies(manifests), workload_pods(manifests)
        assert not policies.ingress_allows(NODE_BRIDGE, pods["amp-pii-service"], 8080), sandbox


def test_the_pii_service_takes_the_workers_token_from_its_secret_into_its_environment(
    lite: list[Manifest],
) -> None:
    spec = find(lite, "Deployment", "amp-pii-service")["spec"]["template"]
    [container] = spec["spec"]["containers"]
    args = container["args"]
    assert "--worker-token-env=AMP_PII_WORKER_TOKEN" in args
    assert "--worker-kind=forwarder" in args
    # TokenReview stays for the forwarder pods (the PII smoke test) and the RAG agent.
    assert "--forwarder-account=system:serviceaccount:amp-runs:forwarder" in args
    assert "--rag-agent-account=system:serviceaccount:amp:amp-rag-agent" in args
    assert [env for env in container["env"] if "LANGFUSE" not in env["name"]] == [
        {
            "name": "AMP_PII_WORKER_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": "amp-pii-worker-token", "key": "token"}},
        }
    ]
    # A new token restarts both pods that hold one; the digest is all the release holds.
    assert spec["metadata"]["annotations"]["amp.pmkdev.github.io/worker-token-digest"] == DIGEST
    sandbox = find(lite, "Deployment", "amp-sandbox-service")["spec"]["template"]
    assert sandbox["metadata"]["annotations"]["amp.pmkdev.github.io/worker-token-digest"] == DIGEST


def test_without_lite_mode_the_pii_service_accepts_service_accounts_only(helm: Path) -> None:
    manifests = Renderer(helm, state_values(values())).platform()
    spec = find(manifests, "Deployment", "amp-pii-service")["spec"]["template"]
    [container] = spec["spec"]["containers"]
    assert not [arg for arg in container["args"] if arg.startswith("--worker-")]
    assert not [env for env in container["env"] if "WORKER" in env["name"]]
    assert "annotations" not in spec["metadata"]


def test_the_pii_service_gets_langfuses_keys_from_their_secret_and_only_with_monitoring(
    helm: Path,
) -> None:
    def environment(enabled: bool) -> list[dict[str, Any]]:
        manifests = Renderer(helm, state_values(values(monitoring={"enabled": enabled}))).platform()
        pod = find(manifests, "Deployment", "amp-pii-service")["spec"]["template"]["spec"]
        return pod["containers"][0].get("env", [])

    assert environment(False) == []
    [url, *keys] = environment(True)
    assert url["name"] == "LANGFUSE_BASE_URL"
    assert [(key["name"], key["valueFrom"]["secretKeyRef"]) for key in keys] == [
        ("LANGFUSE_PUBLIC_KEY", {"name": "amp-langfuse-keys", "key": "public-key"}),
        ("LANGFUSE_SECRET_KEY", {"name": "amp-langfuse-keys", "key": "secret-key"}),
    ]


def test_with_ollama_lite_mode_reaches_ollama_through_the_pii_service_and_the_key_proxy(
    helm: Path,
) -> None:
    ollama = {"address": NODE_BRIDGE.ip, "port": OLLAMA_PORT, "model": "gpt-oss:20b"}
    upstream = {"name": "ollama", "ollama": ollama}
    manifests = Renderer(helm, state_values(values(sandbox=LITE, upstream=upstream))).platform()
    policies, pods = Policies(manifests), workload_pods(manifests)
    # The Worker's one hop is the PII service, whatever the upstream; from there the chain.
    assert policies.ingress_allows(NODE_BRIDGE, pods["amp-pii-service"], 8080)
    assert policies.connects(pods["amp-pii-service"], pods["amp-key-proxy"], 8080)
    assert policies.connects(pods["amp-key-proxy"], NODE_BRIDGE, OLLAMA_PORT)
    assert not policies.connects(pods["amp-key-proxy"], pods["amp-mock-model"], 8080)
    assert not policies.connects(pods["amp-pii-service"], NODE_BRIDGE, OLLAMA_PORT)
    config = find(manifests, "ConfigMap", "amp-key-proxy")["data"]["config.toml"]
    assert f'url = "http://{NODE_BRIDGE.ip}:{OLLAMA_PORT}"' in config


def test_the_sandbox_service_answers_to_the_names_its_service_has(lite: list[Manifest]) -> None:
    metadata = find(lite, "Service", "amp-sandbox-service")["metadata"]
    name, namespace = metadata["name"], metadata["namespace"]
    in_the_cluster = {
        name,
        f"{name}.{namespace}",
        f"{name}.{namespace}.svc",
        f"{name}.{namespace}.svc.cluster.local",
    }
    assert HOSTS - {"127.0.0.1", "localhost", "[::1]"} == in_the_cluster


def test_the_rag_agent_answers_to_the_names_its_service_has(lite: list[Manifest]) -> None:
    metadata = find(lite, "Service", "amp-rag-agent")["metadata"]
    name, namespace = metadata["name"], metadata["namespace"]
    in_the_cluster = {
        name,
        f"{name}.{namespace}",
        f"{name}.{namespace}.svc",
        f"{name}.{namespace}.svc.cluster.local",
    }
    assert RAG_AGENT_HOSTS - {"127.0.0.1", "localhost", "[::1]"} == in_the_cluster


@pytest.mark.parametrize("backend", ["fake", "container", "microvm"])
def test_the_pii_service_knows_the_sandbox_service_by_a_token_of_its_own(
    helm: Path, backend: str
) -> None:
    """In every mode: the runs' logs come from there. The token is for the PII service only;
    the API server's is mounted for the microVM backend alone."""
    manifests = Renderer(
        helm,
        state_values(
            values(
                sandbox={"backend": backend, "workerAddress": "10.42.0.1"},
                microvm={"enabled": backend == "microvm", "kvmGroup": 993},
            )
        ),
    ).platform()
    pod = find(manifests, "Deployment", "amp-sandbox-service")["spec"]["template"]["spec"]
    pii = find(manifests, "Deployment", "amp-pii-service")["spec"]["template"]["spec"]
    [service], [pii_service] = pod["containers"], pii["containers"]
    account = f"system:serviceaccount:amp:{pod['serviceAccountName']}"

    assert f"--sandbox-service-account={account}" in pii_service["args"]
    assert find(manifests, "ServiceAccount", pod["serviceAccountName"])
    assert pod["automountServiceAccountToken"] is (backend == "microvm")
    [token] = [v["projected"]["sources"] for v in pod["volumes"] if v["name"] == "pii-token"]
    assert [source["serviceAccountToken"]["audience"] for source in token] == ["amp-pii-service"]
    [mount] = [m["mountPath"] for m in service["volumeMounts"] if m["name"] == "pii-token"]
    assert f"--pii-token-file={mount}/token" in service["args"]
    assert "--pii-service=http://amp-pii-service.amp.svc:8080" in service["args"]
