"""Real Claude without a stored key (deploy/upstream.sh, docs/real-claude.md, ADR-0006): the
key proxy's release as the switch applies it, rendered (T1). The federated token has one
place, a volume in memory that only the key proxy's pod mounts."""

import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from amp_charts import Renderer, helm_binary, state_values
from amp_charts.render import DEPLOY, releases

FEDERATION = """
federation:
  enabled: true
  ruleId: fdrl_dummy0000
  organizationId: 00000000-0000-0000-0000-000000000000
  serviceAccountId: svac_dummy0000
"""
CREDENTIAL_DIRECTORY = "/run/secrets/model-credential"


@pytest.fixture(scope="session")
def helm() -> Path:
    """The pinned helm (``AMP_HELM``, setup's, or downloaded and checked); never skipped."""
    return helm_binary()


def key_proxy(helm: Path, *values: Path) -> list[dict[str, Any]]:
    renderer = Renderer(helm, state_values({"images": {"tag": "src-test"}}))
    [release] = [r for r in releases() if r.name == "amp-key-proxy"]
    return renderer.render(replace(release, values=(*release.values, *values)))


def pod_spec(manifests: list[dict[str, Any]]) -> dict[str, Any]:
    [deployment] = [m for m in manifests if m["kind"] == "Deployment"]
    return deployment["spec"]["template"]["spec"]


@pytest.fixture
def switched(tmp_path: Path) -> tuple[Path, Path]:
    federation = tmp_path / "federation.yaml"
    federation.write_text(FEDERATION)
    return DEPLOY / "values" / "key-proxy-anthropic.yaml", federation


def mounts(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {mount["name"]: mount for mount in container["volumeMounts"]}


def test_the_federated_token_lives_only_in_the_pods_memory(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    spec = pod_spec(key_proxy(helm, *switched))
    volumes = {volume["name"]: volume for volume in spec["volumes"]}

    assert volumes["credential"]["emptyDir"]["medium"] == "Memory"
    # No Secret at all: neither the dummy's nor one the token could be written to.
    assert not any("secret" in volume for volume in spec["volumes"])
    [refresher] = spec["initContainers"]
    [proxy] = spec["containers"]
    assert mounts(refresher)["credential"]["mountPath"] == CREDENTIAL_DIRECTORY
    assert mounts(proxy)["credential"] == {
        "name": "credential",
        "mountPath": CREDENTIAL_DIRECTORY,
        "readOnly": True,
    }


def test_only_the_refresher_holds_the_pods_identity_and_only_for_anthropic(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    spec = pod_spec(key_proxy(helm, *switched))
    [identity] = [volume for volume in spec["volumes"] if volume["name"] == "identity"]
    [source] = identity["projected"]["sources"]

    assert source["serviceAccountToken"] == {
        "audience": "https://api.anthropic.com",
        "expirationSeconds": 600,
        "path": "token",
    }
    assert spec["automountServiceAccountToken"] is False
    assert spec["serviceAccountName"] == "amp-key-proxy"
    [refresher] = spec["initContainers"]
    [proxy] = spec["containers"]
    assert "identity" in mounts(refresher)
    assert "identity" not in mounts(proxy)


def test_the_refresher_runs_beside_the_key_proxy_under_the_same_restrictions(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    spec = pod_spec(key_proxy(helm, *switched))
    [refresher] = spec["initContainers"]
    [proxy] = spec["containers"]

    assert refresher["restartPolicy"] == "Always"  # a sidecar: started first, kept running
    assert refresher["securityContext"] == proxy["securityContext"]
    assert refresher["image"] == "localhost/amp/cli:src-test"
    environment = {entry["name"]: entry["value"] for entry in refresher["env"]}
    assert environment["ANTHROPIC_FEDERATION_RULE_ID"] == "fdrl_dummy0000"
    token = environment["ANTHROPIC_IDENTITY_TOKEN_FILE"]
    assert token == mounts(refresher)["identity"]["mountPath"] + "/token"


def test_the_key_proxy_reads_the_file_the_refresher_writes(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    manifests = key_proxy(helm, *switched)
    [configmap] = [
        m
        for m in manifests
        if m["kind"] == "ConfigMap" and m["metadata"]["name"] == "amp-key-proxy"
    ]
    config = tomllib.loads(configmap["data"]["config.toml"])
    [refresher] = pod_spec(manifests)["initContainers"]

    assert refresher["args"] == ["--credential-file", config["credential"]["file"]]
    assert config["credential"]["header"] == "authorization"


def test_switching_back_leaves_nothing_of_real_claude(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    mock = DEPLOY / "values" / "key-proxy-mock.yaml"

    assert key_proxy(helm, *switched, mock) == key_proxy(helm)


def test_by_default_there_is_no_refresher_and_no_identity(helm: Path) -> None:
    spec = pod_spec(key_proxy(helm))

    assert "initContainers" not in spec
    assert not any("projected" in volume for volume in spec["volumes"])


def test_the_release_names_its_upstream_for_the_sandbox_service(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    def named(manifests: list[dict[str, Any]]) -> str:
        [configmap] = [
            m
            for m in manifests
            if m["kind"] == "ConfigMap" and m["metadata"]["name"] == "amp-key-proxy-upstream"
        ]
        return configmap["data"]["name"]

    assert named(key_proxy(helm)) == "mock"
    assert named(key_proxy(helm, *switched)) == "anthropic"
