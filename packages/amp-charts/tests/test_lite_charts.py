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
from typing import Any, cast

import pytest
from amp_charts import Address, Pod, Policies, Renderer, helm_binary, state_values, workload_pods
from amp_rag_agent.app import HOSTS as RAG_AGENT_HOSTS
from amp_sandbox.backend import PackagesId
from amp_sandbox.package_pods import PackagePodConfig, fetch_job_manifest
from amp_sandbox_service.interface import HOSTS

API = Address("10.0.0.4")
API_PORT = 6443
OUTSIDE = Address("1.1.1.1")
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


def fetch_job(manifests: list[Manifest]) -> Manifest:
    """The Job of a package fetch, made from the configuration that the chart renders."""
    configmap = find(manifests, "ConfigMap", "amp-sandbox-service-packages")
    config = PackagePodConfig.from_toml(configmap["data"]["packages.toml"])
    return cast(Manifest, fetch_job_manifest(config, PackagesId("pkg-0123456789abcdef")))


def test_lite_modes_package_fetch_runs_in_the_services_own_image_on_the_shared_storage(
    lite: list[Manifest],
) -> None:
    pod = fetch_job(lite)["spec"]["template"]["spec"]
    service = find(lite, "Deployment", "amp-sandbox-service")["spec"]["template"]["spec"]

    [image] = {c["image"] for c in [*pod["initContainers"], *pod["containers"]]}
    assert image == service["containers"][0]["image"]
    assert pod["initContainers"][0]["command"][-1] == f"--canary={API.ip}:{API_PORT}"
    [claim] = [v["persistentVolumeClaim"]["claimName"] for v in pod["volumes"]]
    fetch_claim = find(lite, "PersistentVolumeClaim", claim)
    assert fetch_claim["metadata"]["namespace"] == "amp-runs"
    # Both sides' claims are the same directory of the node.
    [handover] = [v for v in service["volumes"] if v["name"] == "handover"]
    own_claim = find(lite, "PersistentVolumeClaim", handover["persistentVolumeClaim"]["claimName"])
    paths = {
        find(lite, "PersistentVolume", c["spec"]["volumeName"])["spec"]["hostPath"]["path"]
        for c in (fetch_claim, own_claim)
    }
    assert paths == {"/var/lib/amp-handover"}
    # The pod's files are readable by its group (amp_sandbox.package_fetch).
    assert service["securityContext"]["supplementalGroups"] == [
        pod["securityContext"]["runAsGroup"]
    ]
    assert "supplementalGroups" not in pod["securityContext"]


@pytest.mark.parametrize("apparmor", [True, False])
def test_lite_modes_package_fetch_asks_for_apparmor_only_where_the_node_has_it(
    helm: Path, apparmor: bool
) -> None:
    chosen = values(sandbox=LITE, packageFetch={"apparmor": apparmor})
    pod = fetch_job(Renderer(helm, state_values(chosen)).platform())["spec"]["template"]["spec"]
    assert ("appArmorProfile" in pod["securityContext"]) is apparmor
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}


def test_lite_modes_package_fetch_reaches_public_https_and_nothing_else(
    lite: list[Manifest],
) -> None:
    policies, pods = Policies(lite), workload_pods(lite)
    pod = Pod("package-fetch", "amp-runs", fetch_job(lite)["metadata"]["labels"])

    assert policies.connects(pod, OUTSIDE, 443)
    assert not policies.connects(pod, OUTSIDE, 80)
    assert not policies.connects(pod, API, API_PORT)
    assert not policies.connects(pod, NODE_BRIDGE, 443)
    for name, other in pods.items():
        for port in (443, 5432, 6379, 8080, 9090):
            assert not policies.connects(pod, other, port), (name, port)
            assert not policies.connects(other, pod, port), (name, port)
    # Only the sandbox service creates such a pod.
    assert policies.connects(pods["amp-sandbox-service"], API, API_PORT)
    assert not policies.connects(pods["amp-sandbox-service"], OUTSIDE, 443)


def test_lite_modes_sandbox_service_may_manage_jobs_and_create_nothing_else(
    lite: list[Manifest],
) -> None:
    role = find(lite, "Role", "amp-sandbox-service-runs")
    assert role["metadata"]["namespace"] == "amp-runs"
    created = {
        resource
        for rule in role["rules"]
        for resource in rule["resources"]
        if {"create", "update", "patch", "*"} & set(rule["verbs"])
    }
    assert created == {"jobs"}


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
    the API server's is mounted only for the backends that start Jobs."""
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
    assert pod["automountServiceAccountToken"] is (backend != "fake")
    [token] = [v["projected"]["sources"] for v in pod["volumes"] if v["name"] == "pii-token"]
    assert [source["serviceAccountToken"]["audience"] for source in token] == ["amp-pii-service"]
    [mount] = [m["mountPath"] for m in service["volumeMounts"] if m["name"] == "pii-token"]
    assert f"--pii-token-file={mount}/token" in service["args"]
    assert "--pii-service=http://amp-pii-service.amp.svc:8080" in service["args"]
