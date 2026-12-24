"""Real Claude on the local cluster (deploy/upstream.sh, docs/real-claude.md, ADR-0006): the
key proxy's release as the switch applies it, rendered (T1). The federated token has one
place, a volume in memory that only the key proxy's pod mounts; one's own API key has one
too, a Secret that only the key proxy's pod mounts."""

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
    assert refresher["image"] == "localhost/amp/token-refresher:src-test"
    assert "env" not in refresher
    # No shell in its image: the probe is the binary itself, with the configuration the
    # image's entry point names (crates/token-refresher/Dockerfile).
    probe = refresher["startupProbe"]["exec"]["command"]
    assert probe[1:] == ["--config", "/etc/token-refresher/config.toml", "--check"]
    entry_point = ", ".join(f'"{word}"' for word in probe[:-1])
    dockerfile = DEPLOY.parent / "crates" / "token-refresher" / "Dockerfile"
    assert f"ENTRYPOINT [{entry_point}]" in dockerfile.read_text()


def toml(manifests: list[dict[str, Any]], configmap: str) -> dict[str, Any]:
    [found] = [
        m for m in manifests if m["kind"] == "ConfigMap" and m["metadata"]["name"] == configmap
    ]
    return tomllib.loads(found["data"]["config.toml"])


def test_the_refresher_sends_the_identity_to_anthropic_and_nowhere_else(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    manifests = key_proxy(helm, *switched)
    config = toml(manifests, "amp-key-proxy-token-refresher")
    [refresher] = pod_spec(manifests)["initContainers"]

    assert config["exchange"] == {
        "url": "https://api.anthropic.com",
        "federation_rule_id": "fdrl_dummy0000",
        "organization_id": "00000000-0000-0000-0000-000000000000",
        "service_account_id": "svac_dummy0000",
    }
    assert config["identity_token_file"] == mounts(refresher)["identity"]["mountPath"] + "/token"


def test_the_key_proxy_reads_the_file_the_refresher_writes(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    manifests = key_proxy(helm, *switched)
    config = toml(manifests, "amp-key-proxy")
    refresher = toml(manifests, "amp-key-proxy-token-refresher")

    assert refresher["credential_file"] == config["credential"]["file"]
    assert config["credential"]["header"] == "authorization"


def test_switching_back_leaves_nothing_of_real_claude(
    helm: Path, switched: tuple[Path, Path]
) -> None:
    mock = DEPLOY / "values" / "key-proxy-mock.yaml"

    assert key_proxy(helm, *switched, mock) == key_proxy(helm)


@pytest.fixture
def own_key(tmp_path: Path) -> tuple[Path, Path]:
    """The values deploy/upstream.sh claude-key applies."""
    values = tmp_path / "own-key.yaml"
    values.write_text("ownKey: {enabled: true}\ncredential: {header: x-api-key}\n")
    return DEPLOY / "values" / "key-proxy-anthropic.yaml", values


def test_ones_own_key_comes_from_a_secret_that_only_the_key_proxy_mounts(
    helm: Path, own_key: tuple[Path, Path]
) -> None:
    manifests = key_proxy(helm, *own_key)
    spec = pod_spec(manifests)
    config = toml(manifests, "amp-key-proxy")
    [proxy] = spec["containers"]

    mounted = [v["secret"]["secretName"] for v in spec["volumes"] if "secret" in v]
    assert mounted == ["amp-own-api-key"]
    assert "env" not in proxy
    assert "initContainers" not in spec
    assert mounts(proxy)["credential"]["readOnly"] is True
    assert config["upstream"]["url"] == "https://api.anthropic.com"
    assert config["credential"] == {
        "file": f"{CREDENTIAL_DIRECTORY}/credential",
        "header": "x-api-key",
    }
    # Helm keeps what it renders: no Secret, so no key, passes through it.
    assert not any(manifest["kind"] == "Secret" for manifest in manifests)


def test_no_service_knows_the_secret_with_ones_own_key_by_default(helm: Path) -> None:
    values = {
        "images": {"tag": "src-test"},
        "kubeApiServer": {"endpoints": [{"address": "192.0.2.1", "port": 6443}]},
    }

    platform = Renderer(helm, state_values(values)).platform()

    assert platform
    assert "amp-own-api-key" not in str(platform)


def test_the_pods_with_a_real_credential_are_labelled_so_and_no_other(
    helm: Path, switched: tuple[Path, Path], own_key: tuple[Path, Path]
) -> None:
    def label(*values: Path) -> str | None:
        manifests = key_proxy(helm, *values)
        [deployment] = [m for m in manifests if m["kind"] == "Deployment"]
        labels = deployment["spec"]["template"]["metadata"]["labels"]
        return labels.get("amp.pmkdev.github.io/credential")

    assert label() is None
    assert label(*switched) == "federated"
    assert label(*own_key) == "own-key"


def test_switching_back_leaves_nothing_of_ones_own_key(
    helm: Path, own_key: tuple[Path, Path]
) -> None:
    mock = DEPLOY / "values" / "key-proxy-mock.yaml"

    assert key_proxy(helm, *own_key, mock) == key_proxy(helm)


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
