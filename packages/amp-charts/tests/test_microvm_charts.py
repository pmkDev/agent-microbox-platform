"""Full mode's microVM backend in the rendered charts (T1).

The run pods are not in any chart: the sandbox service creates one Job per run
(:func:`amp_sandbox.microvm.job_manifest`) from the configuration the amp-sandbox-service
chart renders. So these tests read that configuration back with the backend's own loader,
build a run pod from it, and evaluate the rendered NetworkPolicies for that pod.
"""

import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from amp_charts import Address, Pod, Policies, Renderer, helm_binary, state_values, workload_pods
from amp_charts.render import DEPLOY
from amp_sandbox.backend import AgentDefinition, PackagesId, RunRequest
from amp_sandbox.microvm import (
    MicroVMConfig,
    job_manifest,
    new_sandbox_id,
)
from amp_sandbox.package_pods import fetch_job_manifest

API = Address("10.0.0.4")
API_PORT = 6443
OUTSIDE = Address("1.1.1.1")
NODE = Address("10.1.0.7")
FULL_MODE = {
    "images": {"tag": "src-test"},
    "kubeApiServer": {"endpoints": [{"address": API.ip, "port": API_PORT}]},
    "sandbox": {"backend": "microvm"},
    "microvm": {"enabled": True, "kvmGroup": 993},
}
Manifest = dict[str, Any]


@pytest.fixture(scope="session")
def helm() -> Path:
    """The pinned helm (``AMP_HELM``, setup's, or downloaded and checked); never skipped."""
    return helm_binary()


@pytest.fixture(scope="session")
def manifests(helm: Path) -> list[Manifest]:
    return Renderer(helm, state_values(FULL_MODE)).platform()


def find(manifests: list[Manifest], kind: str, name: str) -> Manifest:
    [found] = [m for m in manifests if m["kind"] == kind and m["metadata"]["name"] == name]
    return found


@pytest.fixture(scope="session")
def config(manifests: list[Manifest]) -> MicroVMConfig:
    configmap = find(manifests, "ConfigMap", "amp-sandbox-service-microvm")
    return MicroVMConfig.from_toml(configmap["data"]["microvm.toml"])


def test_a_repository_config_can_raise_its_limits_to_what_the_docs_say(
    config: MicroVMConfig,
) -> None:
    # The table of docs/repository-config.md.
    assert config.max_limits == {"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408}


def test_claude_code_has_one_fixed_model(manifests: list[Manifest]) -> None:
    agents = find(manifests, "ConfigMap", "amp-sandbox-service-agents")["data"]["agents.toml"]

    # The spec's default model where Claude is the upstream (docs/spec/amp.md).
    assert tomllib.loads(agents)["agents"]["claude-code"]["model"] == "claude-haiku-5-5"


def run_pod(config: MicroVMConfig, patch: bytes | None = None) -> Pod:
    """A run's pod, or with ``patch`` the pod of its check box."""
    request = RunRequest(
        run_id="20261220T120000Z-0123456789abcdef",
        agent=AgentDefinition("scripted", "scripted", ("amp-forwarder",), "key-proxy"),
        workspace_repository="file:///opt/amp/scenario-workspace",
        base_commit="30e65ce43cc44d196627f55174470980fe94634f",
        task="true",
        patch=patch,
    )
    job = cast(Manifest, job_manifest(config, new_sandbox_id(), request, 60_000))
    labels = cast(dict[str, str], job["spec"]["template"]["metadata"]["labels"])
    return Pod("microvm-run", config.namespace, labels)


def test_the_rendered_configuration_is_one_the_backend_accepts(config: MicroVMConfig) -> None:
    assert config.namespace == "amp-runs"
    assert config.runner_image == "localhost/amp/microvm-runner:src-test"
    assert config.forwarder_image == "localhost/amp/forwarder:src-test"
    assert config.policy_canary == f"{API.ip}:{API_PORT}"
    assert config.kvm_group == 993
    # The resource the device plugin offers: --domain=devic.es, device kvm.
    assert config.kvm_resource == "devic.es/kvm"
    assert config.owner == "amp-sandbox-service"
    assert {name: image.microbox_image for name, image in config.images.items()} == {
        "scripted": "microbox-base",
        "microbox-claude": "microbox-claude",
    }
    assert config.runner_uid not in {image.agent_uid for image in config.images.values()}


def test_the_hand_over_storage_is_one_directory_that_setup_creates_for_both_sides(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    script = (DEPLOY / "microvm.sh").read_text(encoding="utf-8")
    service = find(manifests, "Deployment", "amp-sandbox-service")["spec"]["template"]["spec"]
    [mounted] = [volume for volume in service["volumes"] if volume["name"] == "handover"]
    claims = {
        "amp": mounted["persistentVolumeClaim"]["claimName"],
        "amp-runs": config.handover_claim,
    }

    for namespace, name in claims.items():
        claim = find(manifests, "PersistentVolumeClaim", name)
        volume = find(manifests, "PersistentVolume", claim["spec"]["volumeName"])
        assert claim["metadata"]["namespace"] == namespace
        assert claim["spec"]["storageClassName"] == ""  # else local-path makes another volume
        assert claim["spec"]["accessModes"] == volume["spec"]["accessModes"]
        reference = volume["spec"]["claimRef"]
        assert (reference["namespace"], reference["name"]) == (namespace, name)
        path = volume["spec"]["hostPath"]["path"]
        assert f"AMP_HANDOVER_DIR={path}\n" in script
    # The service writes it, and the run pods' group reads it.
    owner = f"{service['securityContext']['runAsUser']}:{config.runner_uid}"
    assert f"AMP_HANDOVER_OWNER={owner}\n" in script


def test_an_update_ends_the_old_service_first_and_works_on_an_installation(
    manifests: list[Manifest],
) -> None:
    """Never ``Recreate``: an installed Deployment has a ``rollingUpdate``, which Helm leaves
    in place and the API server refuses beside ``Recreate``, so every update would fail."""
    deployment = find(manifests, "Deployment", "amp-sandbox-service")

    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
    }


def _render_sandbox_service(
    helm: Path, tmp_path: Path, extra: str
) -> subprocess.CompletedProcess[str]:
    values = tmp_path / "values.yaml"
    values.write_text(
        "backend: microvm\n"
        "image: {tag: src-test}\n"
        f"kubeApiServer: {{endpoints: [{{address: {API.ip}, port: {API_PORT}}}]}}\n"
        "microvm:\n"
        f"  policyCanary: {API.ip}:{API_PORT}\n"
        f"{extra}"
    )
    return subprocess.run(  # noqa: S603 - the pinned helm, fixed arguments
        [
            str(helm), "template", "amp-sandbox-service",
            str(DEPLOY / "charts" / "amp-sandbox-service"),
            "--namespace", "amp", "--values", str(values),
        ],
        capture_output=True,
        text=True,
        check=False,
    )  # fmt: skip


def test_the_deployment_fails_when_microbox_runs_as_the_guest_agent_uid(
    helm: Path, tmp_path: Path
) -> None:
    """Named test of the spec: microbox's UID equal to an agent UID fails the deployment."""
    assert _render_sandbox_service(helm, tmp_path, "").returncode == 0

    colliding = _render_sandbox_service(helm, tmp_path, "  runnerUid: 1000\n")

    assert colliding.returncode != 0
    assert "guest agent UID" in colliding.stderr


def test_a_microvm_run_pod_reaches_the_pii_service_and_nothing_else(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    policies = Policies(manifests)
    pods = workload_pods(manifests)
    pod = run_pod(config)

    expected = [
        (pods["amp-pii-service"], 8080, True),
        # The box images and toolchains come from the image store (ADR-0022).
        (OUTSIDE, 443, False),
        (OUTSIDE, 80, False),
        (pods["amp-key-proxy"], 8080, False),
        (pods["amp-mock-model"], 8080, False),
        (pods["amp-sandbox-service"], 8080, False),
        (API, API_PORT, False),
        (NODE, 443, False),
    ]
    got = [(dst, port, policies.connects(pod, dst, port)) for dst, port, _ in expected]
    assert got == expected


def test_the_pod_of_a_check_box_reaches_nothing(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    policies = Policies(manifests)
    pods = workload_pods(manifests)
    pod = run_pod(config, patch=b"the agent's patch")

    for destination, port in [
        (pods["amp-pii-service"], 8080),
        (pods["amp-key-proxy"], 8080),
        (pods["amp-mock-model"], 8080),
        (pods["amp-sandbox-service"], 8080),
        (OUTSIDE, 443),
        (OUTSIDE, 80),
        (API, API_PORT),
        (NODE, 443),
    ]:
        assert not policies.connects(pod, destination, port), (destination, port)


def image_store_job(manifests: list[Manifest]) -> Manifest:
    """The pod that fills the image store, as ./setup creates it."""
    return find(manifests, "CronJob", "amp-image-store")["spec"]["jobTemplate"]["spec"]


def test_only_the_job_of_the_image_store_reaches_public_https(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    policies = Policies(manifests)
    labels = image_store_job(manifests)["template"]["metadata"]["labels"]
    pod = Pod("image-store", config.namespace, labels)

    assert policies.connects(pod, OUTSIDE, 443)
    assert not policies.connects(pod, OUTSIDE, 80)
    assert not policies.connects(pod, NODE, 443)
    assert not policies.connects(pod, API, API_PORT)
    for name, other in workload_pods(manifests).items():
        assert not policies.connects(pod, other, 8080), name


def test_the_image_store_is_written_by_its_job_and_only_read_by_run_pods(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    cronjob = find(manifests, "CronJob", "amp-image-store")
    assert cronjob["spec"]["suspend"] is True
    pod = image_store_job(manifests)["template"]["spec"]
    claim = find(manifests, "PersistentVolumeClaim", config.store_claim)
    volume = find(manifests, "PersistentVolume", claim["spec"]["volumeName"])
    assert claim["metadata"]["namespace"] == config.namespace
    assert pod["securityContext"]["runAsUser"] == config.runner_uid
    script = (DEPLOY / "microvm.sh").read_text(encoding="utf-8")
    assert f"AMP_IMAGE_STORE_DIR={volume['spec']['hostPath']['path']}\n" in script
    assert f"AMP_IMAGE_STORE_OWNER={config.runner_uid}:{config.runner_uid}\n" in script
    [container] = pod["containers"]
    assert container["image"] == config.runner_image


def test_the_image_store_gets_what_a_run_can_name(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    [container] = image_store_job(manifests)["template"]["spec"]["containers"]
    images = {a.removeprefix("--image=") for a in container["args"] if a.startswith("--image=")}
    toolchains = {
        a.removeprefix("--toolchain=") for a in container["args"] if a.startswith("--toolchain=")
    }
    assert images == {image.microbox_image for image in config.images.values()}
    # They are those of the microbox release in the runner image: compare
    # images/toolchain-digests.json at its tag when the pin moves. AMP's own must run.
    own = tomllib.loads((DEPLOY.parent / ".amp.toml").read_text(encoding="utf-8"))["toolchains"]
    assert {f"{name}@{version}" for name, version in own.items()} <= toolchains


def fetch_pod(config: MicroVMConfig) -> Pod:
    job = cast(Manifest, fetch_job_manifest(config.packages, PackagesId("pkg-0123456789abcdef")))
    labels = cast(dict[str, str], job["spec"]["template"]["metadata"]["labels"])
    return Pod("package-fetch", config.namespace, labels)


def test_the_package_fetch_reaches_public_https_and_nothing_else(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    policies = Policies(manifests)
    pod = fetch_pod(config)

    assert policies.connects(pod, OUTSIDE, 443)
    assert not policies.connects(pod, OUTSIDE, 80)
    assert not policies.connects(pod, API, API_PORT)
    # Every pod of every chart: no way to a model, and no service of the cluster.
    for name, other in workload_pods(manifests).items():
        for port in (80, 443, 5432, 6379, 6443, 8080, 9090):
            assert not policies.connects(pod, other, port), (name, port)
    # The node, clusters' pod and service ranges, the metadata address, and the rest of what
    # is not public.
    for address in [
        *(NODE.ip, "10.42.0.9", "10.43.0.1", "169.254.169.254", "192.168.1.1", "172.16.0.1"),
        *("100.64.0.1", "127.0.0.1", "0.0.0.1", "192.0.0.1", "198.18.0.1", "224.0.0.1"),
        *("192.0.2.1", "198.51.100.1", "203.0.113.1", "240.0.0.1", "255.255.255.255"),
        *("192.88.99.1",),
    ]:
        assert not policies.connects(pod, Address(address), 443), address


def test_no_pod_can_connect_to_the_package_fetch(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    policies = Policies(manifests)
    for other in [run_pod(config), *workload_pods(manifests).values()]:
        assert not policies.connects(other, fetch_pod(config), 8080)


def test_with_the_microvm_backend_the_sandbox_service_reaches_the_api_server_and_pii_service(
    manifests: list[Manifest], config: MicroVMConfig
) -> None:
    policies = Policies(manifests)
    pods = workload_pods(manifests)
    service = pods["amp-sandbox-service"]

    assert policies.connects(service, API, API_PORT)
    assert policies.connects(service, pods["amp-pii-service"], 8080)
    for destination, port in [
        (run_pod(config), 8443),
        (pods["amp-key-proxy"], 8080),
        (OUTSIDE, 443),
    ]:
        assert not policies.connects(service, destination, port)


def test_the_sandbox_service_may_manage_only_run_jobs_their_input_and_logs(
    manifests: list[Manifest],
) -> None:
    role = find(manifests, "Role", "amp-sandbox-service-runs")
    assert role["metadata"]["namespace"] == "amp-runs"
    granted = {
        (group, resource, verb)
        for rule in role["rules"]
        for group in rule["apiGroups"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    assert granted == {
        ("batch", "jobs", "create"),
        ("batch", "jobs", "get"),
        ("batch", "jobs", "list"),
        ("batch", "jobs", "delete"),
        ("", "configmaps", "create"),
        ("", "configmaps", "delete"),
        ("", "pods", "get"),
        ("", "pods", "list"),
        ("", "pods", "deletecollection"),
        ("", "pods/log", "get"),
    }
    # Nothing cluster-wide for it.
    assert not [
        m
        for m in manifests
        if m["kind"] in ("ClusterRole", "ClusterRoleBinding")
        and "amp-sandbox-service" in m["metadata"]["name"]
    ]


def test_only_the_device_plugin_is_privileged_and_it_runs_outside_amps_namespaces(
    manifests: list[Manifest],
) -> None:
    privileged: list[tuple[str, str]] = []
    for manifest in manifests:
        if manifest["kind"] not in ("Deployment", "DaemonSet", "StatefulSet", "Job", "Pod"):
            continue
        template = manifest if manifest["kind"] == "Pod" else manifest["spec"]["template"]
        pod_spec = cast(dict[str, Any], template["spec"])
        containers = cast(
            list[dict[str, Any]],
            [*pod_spec.get("initContainers", []), *pod_spec.get("containers", [])],
        )
        for container in containers:
            context = cast(dict[str, Any], container.get("securityContext") or {})
            if context.get("privileged"):
                privileged.append((manifest["metadata"]["namespace"], manifest["metadata"]["name"]))
    assert privileged == [("kube-system", "amp-kvm-device-plugin")]
    plugin = find(manifests, "DaemonSet", "amp-kvm-device-plugin")
    [container] = plugin["spec"]["template"]["spec"]["containers"]
    assert "@sha256:" in container["image"]
    assert container["args"][0] == "--domain=devic.es"
    assert "path: /dev/kvm" in container["args"][2]


def test_without_full_mode_nothing_of_the_microvm_backend_is_deployed(helm: Path) -> None:
    lite: Callable[[], list[Manifest]] = Renderer(
        helm,
        state_values(
            {
                "images": {"tag": "src-test"},
                "kubeApiServer": {"endpoints": [{"address": API.ip, "port": API_PORT}]},
            }
        ),
    ).platform
    names = {(m["kind"], m["metadata"]["name"]) for m in lite()}
    assert ("DaemonSet", "amp-kvm-device-plugin") not in names
    assert ("ConfigMap", "amp-forwarder") not in names
    assert ("ConfigMap", "amp-sandbox-service-microvm") not in names
    assert "PersistentVolume" not in {kind for kind, _ in names}
