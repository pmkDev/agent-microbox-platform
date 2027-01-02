"""The microVM backend's configuration and the run pod it describes (T1).

The Job a run gets is built by :func:`amp_sandbox.microvm.job_manifest` alone; these tests
check its security properties on the manifest. That Kubernetes and libkrun behave as the
manifest asks is T2's (``t2_microvm_backend.py``).
"""

import dataclasses
import json
from pathlib import Path
from typing import Any, cast

import pytest
from amp_sandbox.backend import AgentDefinition, BackendError, PackagesId, RunRequest
from amp_sandbox.jobs import stuck_container
from amp_sandbox.microvm import (
    FORWARDER_CA_DIR,
    AgentImage,
    AgentUidCollisionError,
    MicroVMConfig,
    MicroVMConfigError,
    job_manifest,
    new_sandbox_id,
    run_input,
)
from amp_sandbox.microvm_runner import RunInput
from amp_sandbox.package_pods import fetch_job_manifest

CONFIG_TOML = """
namespace = "amp-runs"
runner_image = "localhost/amp/microvm-runner:src-test"
forwarder_image = "localhost/amp/forwarder:src-test"
runner_uid = 10001
policy_canary = "10.0.0.4:6443"
kvm_group = 993

[images.scripted]
microbox_image = "microbox-base"
agent_uid = 1000

[images.microbox-claude]
microbox_image = "microbox-claude"
agent_uid = 1000
"""

AGENT = AgentDefinition(
    name="scripted",
    image="scripted",
    profiles=("amp-forwarder",),
    secret_source="key-proxy",  # noqa: S106 - names the credential holder, not a credential
)
REQUEST = RunRequest(
    run_id="20261220T120000Z-0123456789abcdef",
    agent=AGENT,
    workspace_repository="file:///opt/amp/scenario-workspace",
    base_commit="30e65ce43cc44d196627f55174470980fe94634f",
    task="true",
)
#: The same run's check box.
CHECK_REQUEST = dataclasses.replace(REQUEST, patch=b"diff --git a/x b/x\n")


@pytest.fixture
def config() -> MicroVMConfig:
    return MicroVMConfig.from_toml(CONFIG_TOML)


def pod_spec(config: MicroVMConfig, request: RunRequest = REQUEST) -> dict[str, Any]:
    job = job_manifest(config, new_sandbox_id(), request, 60_000)
    return cast(dict[str, Any], job)["spec"]["template"]["spec"]


def containers(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in [*spec["initContainers"], *spec["containers"]]}


def effective_uid(spec: dict[str, Any], container: dict[str, Any]) -> int:
    return int(
        container.get("securityContext", {}).get("runAsUser", spec["securityContext"]["runAsUser"])
    )


# --- the UID rule (spec, ADR-0004) --------------------------------------------------------


def test_microbox_must_not_run_as_the_guest_agent_uid() -> None:
    """The deployment fails when microbox's UID equals an agent image's guest agent UID."""
    colliding = CONFIG_TOML.replace("runner_uid = 10001", "runner_uid = 1000")

    with pytest.raises(AgentUidCollisionError, match="guest agent UID"):
        MicroVMConfig.from_toml(colliding)


def test_the_uid_rule_reads_each_agent_images_own_uid(config: MicroVMConfig) -> None:
    # The fixed images will have another agent UID (100000): the rule is not about 1000.
    images = {**config.images, "fixed": AgentImage("microbox-claude", 100000)}
    dataclasses.replace(config, images=images)

    with pytest.raises(AgentUidCollisionError):
        dataclasses.replace(config, images=images, runner_uid=100000)


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_microbox_runs_as_the_runner_uid_and_no_container_runs_as_an_agent_uid(
    config: MicroVMConfig, request_: RunRequest
) -> None:
    spec = pod_spec(config, request_)

    assert effective_uid(spec, containers(spec)["microbox"]) == config.runner_uid
    agent_uids = {image.agent_uid for image in config.images.values()}
    for container in containers(spec).values():
        assert effective_uid(spec, container) not in agent_uids | {0}, container["name"]


# --- Pod Security (restricted) ----------------------------------------------------------


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_the_run_pod_meets_the_restricted_pod_security_standard(
    config: MicroVMConfig, request_: RunRequest
) -> None:
    spec = pod_spec(config, request_)

    pod = spec["securityContext"]
    assert pod["runAsNonRoot"] is True
    assert pod["seccompProfile"] == {"type": "RuntimeDefault"}
    assert pod["appArmorProfile"] == {"type": "RuntimeDefault"}
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        assert not spec.get(key), key
    allowed = {"configMap", "secret", "emptyDir", "projected", "persistentVolumeClaim"}
    for volume in spec["volumes"]:
        assert set(volume) - {"name"} <= allowed, volume
    for container in containers(spec).values():
        context = container["securityContext"]
        assert context["allowPrivilegeEscalation"] is False, container["name"]
        assert context["privileged"] is False, container["name"]
        assert context["capabilities"] == {"drop": ["ALL"]}, container["name"]
        assert context["readOnlyRootFilesystem"] is True, container["name"]
        assert "ports" not in container


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_only_microbox_gets_kvm_and_only_through_the_device_plugin(
    config: MicroVMConfig, request_: RunRequest
) -> None:
    spec = pod_spec(config, request_)

    for name, container in containers(spec).items():
        limits = container.get("resources", {}).get("limits", {})
        assert (config.kvm_resource in limits) == (name == "microbox"), name
        assert not any("/dev" in m["mountPath"] for m in container.get("volumeMounts", []))
    assert containers(spec)["microbox"]["resources"]["limits"][config.kvm_resource] == "1"
    assert spec["securityContext"]["supplementalGroups"] == [993]


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_only_microbox_sees_a_workspace_and_only_its_own_runs(
    config: MicroVMConfig, request_: RunRequest
) -> None:
    """The hand-over storage holds other runs' repositories: a pod gets one directory of it."""
    sandbox = new_sandbox_id()
    job = cast(dict[str, Any], job_manifest(config, sandbox, request_, 60_000))
    spec = job["spec"]["template"]["spec"]

    [claim] = [v for v in spec["volumes"] if v["name"] == "workspace"]
    assert claim["persistentVolumeClaim"] == {"claimName": "amp-handover", "readOnly": True}
    mounts = [
        (name, mount["mountPath"], mount.get("subPath"), mount.get("readOnly"))
        for name, container in containers(spec).items()
        for mount in container.get("volumeMounts", [])
        if mount["name"] == claim["name"]
    ]
    assert mounts == [("microbox", "/var/run/amp/workspace", sandbox, True)]


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_microbox_alone_mounts_the_image_store_and_cannot_write_it(
    config: MicroVMConfig, request_: RunRequest
) -> None:
    spec = pod_spec(config, request_)

    [volume] = [v for v in spec["volumes"] if v["name"] == "image-store"]
    assert volume["persistentVolumeClaim"] == {"claimName": "amp-image-store", "readOnly": True}
    mounts = [
        (name, mount["mountPath"], mount.get("readOnly"))
        for name, container in containers(spec).items()
        for mount in container.get("volumeMounts", [])
        if mount["name"] == "image-store"
    ]
    assert mounts == [("microbox", "/var/run/amp/store", True)]


# --- the model path ---------------------------------------------------------------------


def test_only_the_forwarder_holds_the_audience_bound_token(config: MicroVMConfig) -> None:
    spec = pod_spec(config)

    assert spec["automountServiceAccountToken"] is False
    assert spec["serviceAccountName"] == "forwarder"
    [token] = [v for v in spec["volumes"] if v["name"] == "forwarder-token"]
    [source] = token["projected"]["sources"]
    assert source["serviceAccountToken"]["audience"] == "amp-pii-service"
    holders = [
        name
        for name, c in containers(spec).items()
        if any(m["name"] in ("forwarder-token", "forwarder-tls") for m in c.get("volumeMounts", []))
    ]
    assert holders == ["forwarder"]


def test_the_forwarder_is_a_sidecar_with_the_run_id_and_microbox_gets_its_ca(
    config: MicroVMConfig,
) -> None:
    spec = pod_spec(config)

    forwarder = containers(spec)["forwarder"]
    assert forwarder["restartPolicy"] == "Always"
    assert forwarder["args"][:2] == ["--run-id", REQUEST.run_id]
    mounts = {m["mountPath"]: m["name"] for m in containers(spec)["microbox"]["volumeMounts"]}
    assert mounts[FORWARDER_CA_DIR] == "forwarder-ca"
    [ca] = [v for v in spec["volumes"] if v["name"] == "forwarder-ca"]
    # Only the CA certificate: the profile refuses a file with a private key.
    assert ca["configMap"]["items"] == [{"key": "ca.pem", "path": "ca.pem"}]


def test_who_registered_as_the_process_recorder_outlives_the_forwarder_in_a_volume_of_its_own(
    config: MicroVMConfig,
) -> None:
    spec = pod_spec(config)

    option, directory = containers(spec)["forwarder"]["args"][2:]
    assert option == "--recorder-dir"
    mounted = [
        (name, mount["name"])
        for name, container in containers(spec).items()
        for mount in container.get("volumeMounts", [])
        if mount["mountPath"] == directory or mount["name"] == "forwarder-recorder"
    ]
    assert mounted == [("forwarder", "forwarder-recorder")]
    [volume] = [v for v in spec["volumes"] if v["name"] == "forwarder-recorder"]
    # It lives as long as the pod, not as long as a container of it.
    assert set(volume) == {"name", "emptyDir"}


def test_a_check_box_has_no_model_path(config: MicroVMConfig) -> None:
    """Neither the forwarder, nor the identity the PII service asks for, nor the label that the
    NetworkPolicies let reach it."""
    job = cast(dict[str, Any], job_manifest(config, new_sandbox_id(), CHECK_REQUEST, 60_000))
    pod = job["spec"]["template"]
    spec = pod["spec"]

    assert pod["metadata"]["labels"]["app.kubernetes.io/component"] == "check"
    assert list(containers(spec)) == ["gate", "microbox"]
    assert containers(spec)["microbox"]["command"] == ["amp-microvm-runner", "check"]
    assert spec["serviceAccountName"] == "default"
    assert spec["automountServiceAccountToken"] is False
    assert {volume["name"] for volume in spec["volumes"]} == {
        "input",
        "image-store",
        "workspace",
        "work",
    }
    assert "forwarder" not in json.dumps(job)


def test_nothing_of_the_run_starts_before_the_policy_gate(config: MicroVMConfig) -> None:
    spec = pod_spec(config)

    gate = spec["initContainers"][0]
    assert gate["name"] == "gate"
    assert gate["command"] == ["amp-microvm-runner", "gate", "--canary=10.0.0.4:6443"]
    assert [c["name"] for c in spec["initContainers"]] == ["gate", "forwarder"]


def test_the_run_pod_wears_the_run_label_and_the_backends_labels(config: MicroVMConfig) -> None:
    sandbox = new_sandbox_id()
    job = cast(dict[str, Any], job_manifest(config, sandbox, REQUEST, 60_000))

    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/component"] == "run"
    assert labels["app.kubernetes.io/name"] == "amp-microvm-run"
    assert labels["amp.pmkdev.github.io/sandbox"] == sandbox
    assert labels["amp.pmkdev.github.io/sandbox-owner"] == "amp-sandbox-service"
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 900 + 60 + 120


# --- the run's input ----------------------------------------------------------------------


def test_the_agent_image_decides_the_microbox_image_and_the_agent_uid(
    config: MicroVMConfig,
) -> None:
    document = run_input(config, REQUEST, 60_000)

    assert document["microbox_image"] == "microbox-base"
    assert document["agent_uid"] == 1000
    assert document["profiles"] == ["amp-forwarder"]


def test_the_run_pods_size_decides_what_a_repository_can_raise_its_limits_to(
    config: MicroVMConfig,
) -> None:
    smaller = dataclasses.replace(config, memory_limit="5Gi", work_size_limit="12288Mi")

    assert config.max_limits == {"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408}
    # The box's default size is always there.
    assert smaller.max_limits == {"vcpus": 8, "memory_mib": 4096, "disk_mib": 5120}
    assert run_input(config, REQUEST, 60_000)["max_limits"] == config.max_limits


def test_the_runner_reads_what_the_backend_writes(config: MicroVMConfig, tmp_path: Path) -> None:
    agent = dataclasses.replace(AGENT, model="claude-haiku-5-5")
    request = dataclasses.replace(REQUEST, agent=agent)
    file = tmp_path / "run.json"
    file.write_text(json.dumps(run_input(config, request, 60_000)))

    run = RunInput.load(file)

    assert (run.model, run.max_limits) == ("claude-haiku-5-5", config.max_limits)
    assert (run.run_id, run.base_commit) == (REQUEST.run_id, REQUEST.base_commit)


def test_an_agent_image_without_a_microbox_image_is_refused(config: MicroVMConfig) -> None:
    unknown = RunRequest(
        run_id="r",
        agent=AgentDefinition("x", "unknown-image", ("offline",), "key-proxy"),
        workspace_repository="file:///w",
        base_commit="0" * 40,
        task="true",
    )

    with pytest.raises(BackendError, match="unknown-image"):
        run_input(config, unknown, 60_000)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (('namespace = "amp-runs"', 'namespace = "Amp Runs"'), "namespace"),
        (('policy_canary = "10.0.0.4:6443"', 'policy_canary = "10.0.0.4"'), "policy_canary"),
        (("runner_uid = 10001", "runner_uid = 0"), "runner_uid"),
        (("kvm_group = 993", 'kvm_group = "kvm"'), "kvm_group"),
        (("kvm_group = 993", "kvm_group = 993\nprivileged = true"), "unknown keys"),
        (
            (
                "agent_uid = 1000\n\n[images.microbox",
                "agent_uid = 1000\nuid = 1\n\n[images.microbox",
            ),
            "exactly",
        ),
    ],
)
def test_a_bad_configuration_is_refused(change: tuple[str, str], message: str) -> None:
    with pytest.raises(MicroVMConfigError, match=message):
        MicroVMConfig.from_toml(CONFIG_TOML.replace(*change, 1))


def test_a_container_that_cannot_start_is_reported_and_a_slow_one_is_not() -> None:
    def pod(reason: str) -> dict[str, object]:
        waiting = {"reason": reason, "message": "image not present"}
        return {
            "status": {"containerStatuses": [{"name": "microbox", "state": {"waiting": waiting}}]}
        }

    assert (
        stuck_container(pod("ErrImageNeverPull")) == "microbox: ErrImageNeverPull image not present"
    )
    assert stuck_container(pod("ContainerCreating")) is None
    assert stuck_container({"status": {}}) is None


# --- the pod of the package fetch (ADR-0020) ------------------------------------------------

PACKAGES = PackagesId("pkg-0123456789abcdef")


@pytest.fixture
def fetch(config: MicroVMConfig) -> dict[str, Any]:
    return cast(dict[str, Any], fetch_job_manifest(config.packages, PACKAGES))["spec"]["template"]


def test_the_fetch_pod_holds_no_credential_and_nothing_of_the_run_but_its_lockfiles(
    fetch: dict[str, Any],
) -> None:
    spec = fetch["spec"]

    assert spec["automountServiceAccountToken"] is False
    assert spec["serviceAccountName"] == "default"
    # One volume: no Secret, no projected token, no ConfigMap with the task.
    assert [set(volume) for volume in spec["volumes"]] == [{"name", "persistentVolumeClaim"}]
    pod = containers(spec)
    assert set(pod) == {"gate", "fetch"}
    assert not any("env" in container or "envFrom" in container for container in pod.values())
    assert "volumeMounts" not in pod["gate"]
    assert pod["fetch"]["volumeMounts"] == [
        {
            "name": "handover",
            "mountPath": "/var/run/amp/lockfiles",
            "subPath": f"{PACKAGES}/lockfiles",
            "readOnly": True,
        },
        {
            "name": "handover",
            "mountPath": "/var/run/amp/packages",
            "subPath": f"{PACKAGES}/packages",
        },
        {
            "name": "handover",
            "mountPath": "/var/run/amp/package-cache",
            "subPath": "package-cache",
            "readOnly": True,
        },
    ]


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_no_run_pod_sees_the_package_cache(config: MicroVMConfig, request_: RunRequest) -> None:
    sandbox = new_sandbox_id()
    with_packages = dataclasses.replace(request_, packages=PACKAGES)
    job = cast(dict[str, Any], job_manifest(config, sandbox, with_packages, 60_000))

    mounts = [
        mount
        for container in containers(job["spec"]["template"]["spec"]).values()
        for mount in container.get("volumeMounts", [])
        if mount["name"] == "workspace"
    ]
    # Two directories of its own run, never the storage as a whole.
    assert {mount["subPath"] for mount in mounts} == {sandbox, f"{PACKAGES}/packages"}


def test_the_fetch_pod_is_confined_and_starts_behind_its_policy(
    config: MicroVMConfig, fetch: dict[str, Any]
) -> None:
    spec = fetch["spec"]

    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert "supplementalGroups" not in spec["securityContext"]  # not the host's kvm group
    for container in containers(spec).values():
        security = container["securityContext"]
        assert security["allowPrivilegeEscalation"] is False
        assert security["readOnlyRootFilesystem"] is True
        assert security["capabilities"] == {"drop": ["ALL"]}
        assert config.kvm_resource not in container["resources"]["limits"]
        assert "memory" in container["resources"]["limits"]
    [gate] = spec["initContainers"]
    assert gate["command"] == ["amp-microvm-runner", "gate", f"--canary={config.policy_canary}"]
    # Another name than a run pod's: no policy of theirs is its, above all not the PII service's.
    labels = fetch["metadata"]["labels"]
    assert labels["app.kubernetes.io/name"] == "amp-package-fetch"
    assert labels["app.kubernetes.io/component"] not in ("run", "check")


@pytest.mark.parametrize("request_", [REQUEST, CHECK_REQUEST], ids=["run", "check"])
def test_the_agents_box_and_the_check_box_get_the_same_packages_read_only(
    config: MicroVMConfig, request_: RunRequest
) -> None:
    without = containers(pod_spec(config, request_))
    pod = containers(pod_spec(config, dataclasses.replace(request_, packages=PACKAGES)))

    [mount] = [m for m in pod["microbox"]["volumeMounts"] if m["mountPath"].endswith("packages")]
    assert mount == {
        "name": "workspace",
        "mountPath": "/var/run/amp/packages",
        "subPath": f"{PACKAGES}/packages",
        "readOnly": True,
    }
    pod["microbox"]["volumeMounts"].remove(mount)
    for name, container in pod.items():
        assert not [m for m in container.get("volumeMounts", []) if "subPath" in m
                    and str(PACKAGES) in m["subPath"]], name  # fmt: skip
    assert pod["microbox"]["volumeMounts"][1]["subPath"].startswith("mvm-")
    assert len(without["microbox"]["volumeMounts"]) == len(pod["microbox"]["volumeMounts"])
