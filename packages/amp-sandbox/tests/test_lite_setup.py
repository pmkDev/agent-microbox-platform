"""What ./setup --mode lite gives the container backend's Worker (deploy/lite.sh), T1.

The Worker sends every sandbox model call to the PII service in the cluster (ADR-0014),
whatever the key proxy's upstream: the mock model or Ollama. Its two tokens are generated
here, kept in cluster Secrets and handed to ``wrangler dev`` in an env file only this user
can read; nothing secret is on wrangler's command line. And the host firewall closes the
egress sidecars' control port to everything but this machine (deploy/lite-firewall.sh).

The functions run in bash, sourced as ./setup sources them, with ``amp_kubectl`` and
``amp_secret_apply`` replaced by fakes over a directory of Secret values.
"""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[3]
TOKEN_SHAPE = re.compile(r"amp-lite-[0-9a-f]{64}")
OLD_DUMMY = "dummy-worker-token-0000"
PII_URL = "http://10.43.0.20:8080"

# Fakes for the cluster: Secret amp/<name> is the file $SECRETS/<name>.
_FAKES = r"""
amp_kubectl() {
  # get secret --namespace amp <name> --output jsonpath={.data.token}
  [ "$1 $2" = "get secret" ] || return 1
  [ -f "$SECRETS/$5" ] || return 1
  base64 -w0 <"$SECRETS/$5"
}
amp_secret_apply() { printf '%s' "$4" >"$SECRETS/$2"; }
"""


def bash(state: Path, script: str, **env: str) -> subprocess.CompletedProcess[str]:
    secrets = state / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    preamble = (
        "set -euo pipefail\n"
        f'AMP_ROOT="{REPOSITORY}"\n'
        '. "$AMP_ROOT/deploy/lib.sh"\n'
        '. "$AMP_ROOT/deploy/lite.sh"\n' + _FAKES
    )
    return subprocess.run(  # noqa: S603 - bash with this test's own script
        ["bash", "-c", preamble + script],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "AMP_STATE_DIR": str(state),
            "SECRETS": str(secrets),
            "AMP_NON_INTERACTIVE": "1",
            **env,
        },
    )


def secret(state: Path, name: str) -> str:
    return (state / "secrets" / name).read_text()


@pytest.mark.parametrize("upstream", ["mock", "ollama"])
def test_wrangler_gets_the_pii_service_as_its_upstream_and_no_secret_on_its_command_line(
    tmp_path: Path, upstream: str
) -> None:
    done = bash(tmp_path, f'amp_lite_wrangler_args 10.42.0.1 "{PII_URL}"', AMP_UPSTREAM=upstream)
    assert done.returncode == 0, done.stderr
    args = done.stdout.splitlines()
    assert args[:5] == ["dev", "--ip", "10.42.0.1", "--port", "8787"]
    assert args[args.index("--env-file") + 1] == str(tmp_path / "lite" / "worker.env")
    assert [args[i + 1] for i, arg in enumerate(args) if arg == "--var"] == [
        f"MODEL_UPSTREAM:{PII_URL}"
    ]
    joined = " ".join(args)
    for secret_name in ("API_TOKEN", "PII_SERVICE_TOKEN", "MODEL_CREDENTIAL", "dummy-"):
        assert secret_name not in joined


def test_the_tokens_are_generated_once_and_an_old_dummy_is_replaced(tmp_path: Path) -> None:
    (tmp_path / "secrets").mkdir(parents=True)
    (tmp_path / "secrets" / "amp-sandbox-worker-token").write_text(OLD_DUMMY)

    first = bash(tmp_path, "amp_lite_tokens")
    assert first.returncode == 0, first.stderr
    api, pii = (
        secret(tmp_path, "amp-sandbox-worker-token"),
        secret(tmp_path, "amp-pii-worker-token"),
    )
    assert TOKEN_SHAPE.fullmatch(api)
    assert TOKEN_SHAPE.fullmatch(pii)
    assert api != pii
    assert first.stdout.count("[done]") == 2
    assert api not in first.stdout + first.stderr, "a token is never printed"

    second = bash(tmp_path, "amp_lite_tokens")
    assert second.stdout.count("[already done]") == 2
    assert "[done]" not in second.stdout
    assert secret(tmp_path, "amp-sandbox-worker-token") == api


def test_a_new_token_is_random(tmp_path: Path) -> None:
    done = bash(tmp_path, "amp_lite_new_token; amp_lite_new_token")
    first, second = done.stdout.split()
    assert TOKEN_SHAPE.fullmatch(first)
    assert TOKEN_SHAPE.fullmatch(second)
    assert first != second


def test_the_env_file_holds_both_tokens_for_this_user_only(tmp_path: Path) -> None:
    first = bash(tmp_path, "amp_lite_tokens >/dev/null; amp_lite_env_file")
    assert first.returncode == 0, first.stderr
    env_file = tmp_path / "lite" / "worker.env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    api, pii = (
        secret(tmp_path, "amp-sandbox-worker-token"),
        secret(tmp_path, "amp-pii-worker-token"),
    )
    assert env_file.read_text() == f"API_TOKEN={api}\nPII_SERVICE_TOKEN={pii}\n"
    assert "[done]" in first.stdout
    assert api not in first.stdout + first.stderr

    second = bash(tmp_path, "amp_lite_env_file")
    assert "[already done]" in second.stdout
    assert list((tmp_path / "lite").iterdir()) == [env_file], "no temporary file is left"


def test_the_env_file_is_refused_without_generated_tokens(tmp_path: Path) -> None:
    (tmp_path / "secrets").mkdir(parents=True)
    (tmp_path / "secrets" / "amp-sandbox-worker-token").write_text(OLD_DUMMY)
    done = bash(tmp_path, "amp_lite_env_file")
    assert done.returncode != 0
    assert not (tmp_path / "lite" / "worker.env").exists()


def test_a_new_token_changes_the_digest_and_the_workers_fingerprint(tmp_path: Path) -> None:
    script = (
        "amp_lite_tokens >/dev/null; amp_lite_env_file >/dev/null;"
        f' amp_lite_token_digest; amp_lite_fingerprint 10.42.0.1 "{PII_URL}"'
    )
    before = bash(tmp_path, script).stdout.split()
    assert len(before) == 2
    assert bash(tmp_path, script).stdout.split() == before, "stable while nothing changes"
    (tmp_path / "secrets" / "amp-pii-worker-token").unlink()
    after = bash(tmp_path, script).stdout.split()
    assert after[0] != before[0]
    assert after[1] != before[1]
    other_url = bash(tmp_path, "amp_lite_fingerprint 10.42.0.1 http://10.43.0.21:8080").stdout
    assert other_url.strip() != after[1]


def test_setup_replaces_a_worker_whose_sidecar_guard_is_gone(tmp_path: Path) -> None:
    """Without its guard no sandbox starts (ADR-0016), so a healthy Worker is not enough."""
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\n[ "$1" = events ] && exec sleep 60\nexit 0\n')
    stub.chmod(0o755)
    script = f"""
amp_lite_fw_present() {{ :; }}
amp_lite_worker_healthy() {{ :; }}
amp_already() {{ echo already; }}
amp_lite_worker_stop() {{ echo stopped; kill -- "-$worker"; exit 0; }}
amp_lite_tokens >/dev/null; amp_lite_env_file >/dev/null
setsid "$AMP_LITE_GUARD" sleep 60 >/dev/null 2>&1 &
worker=$!
trap 'kill -- "-$worker" 2>/dev/null || true' EXIT
echo "$worker" >"$AMP_LITE_DIR/wrangler.pid"
amp_lite_fingerprint 10.42.0.1 {PII_URL} >"$AMP_LITE_DIR/wrangler.fingerprint"
for _ in $(seq 50); do pgrep --pgroup "$worker" --exact sleep >/dev/null && break; sleep 0.1; done
amp_lite_worker 10.42.0.1 {PII_URL}
pgrep --pgroup "$worker" --full "$AMP_LITE_GUARD" | xargs kill -9
for _ in $(seq 50); do amp_lite_guard_runs "$worker" || break; sleep 0.1; done
amp_lite_worker 10.42.0.1 {PII_URL}
"""
    result = bash(tmp_path, script, PATH=f"{stub.parent}:{os.environ['PATH']}")
    assert result.stdout.split() == ["already", "stopped"], result.stderr


def test_the_firewall_closes_the_sidecars_control_port_to_forwarded_traffic(
    tmp_path: Path,
) -> None:
    done = bash(
        tmp_path,
        "AMP_LITE_FW_IF=docker0 AMP_LITE_FW_SUBNET=172.17.0.0/16 AMP_LITE_FW_GATEWAY=172.17.0.1"
        " amp_lite_fw_rules",
    )
    assert done.returncode == 0, done.stderr
    rules = done.stdout.splitlines()
    tag = "-m comment --comment amp-lite"
    assert (
        "DOCKER-USER -o docker0 -p tcp -m tcp --dport 39001 -m conntrack --ctstate NEW"
        f" {tag} -j DROP"
    ) in rules
    # What docker-proxy relays as this machine: Docker's published ports, which come from
    # the kernel's local port range, only over loopback and from the bridge.
    low, high = Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()
    assert (
        f"INPUT -p tcp -m tcp --dport {low}:{high} -m conntrack --ctstate NEW {tag}"
        " -j AMP-LITE-PORTS"
    ) in rules
    ports = [rule for rule in rules if rule.startswith("AMP-LITE-PORTS ")]
    assert ports == [
        f"AMP-LITE-PORTS -i lo {tag} -j RETURN",
        f"AMP-LITE-PORTS -i docker0 {tag} -j RETURN",
        f"AMP-LITE-PORTS {tag} -j DROP",
    ]
    six = bash(tmp_path, "amp_lite_fw6_rules")
    assert six.stdout.splitlines() == [
        f"INPUT ! -i lo -p tcp -m tcp --dport {low}:{high} -m conntrack --ctstate NEW {tag} -j DROP"
    ]


# Fakes for the download and for cosign, which refuses the image that $REFUSED names.
_COSIGN = r"""
amp_fetch() {
  echo fetched >>"$SECRETS/fetches"
  printf '#!/bin/sh\nfor image; do :; done\necho "$*" >>"$SECRETS/verified"\n%s\n' \
    'case $image in *"$REFUSED"*) exit 1 ;; esac' >"$2"
}
AMP_LITE_COSIGN_PAUSE_S=0
"""


def test_the_toolchains_signatures_are_checked_once(tmp_path: Path) -> None:
    dockerfile = (REPOSITORY / "workers/sandbox/container/Dockerfile").read_text()
    built = re.findall(r"^FROM (ghcr\.io/\S+) AS toolchain-", dockerfile, re.MULTILINE)
    assert len(built) == 4
    assert all(re.search(r"@sha256:[0-9a-f]{64}$", image) for image in built)

    first = bash(tmp_path, _COSIGN + "amp_lite_toolchains", REFUSED="none")
    second = bash(tmp_path, _COSIGN + "amp_lite_toolchains", REFUSED="none")

    assert first.returncode == 0, first.stderr
    assert "[already done]" in second.stdout
    calls = (tmp_path / "secrets" / "verified").read_text().splitlines()
    assert sorted(call.split()[-1] for call in calls) == sorted(built)
    identity = "https://github.com/pmkDev/agent-microbox/.github/workflows/images.yml"
    assert all(f"--certificate-identity {identity}@refs/heads/main " in call for call in calls)


def test_another_cosign_checks_the_signatures_again(tmp_path: Path) -> None:
    for version in ("the first", "the first", "a newer"):
        done = bash(
            tmp_path,
            _COSIGN + f"COSIGN_SHA256='{version}'; amp_lite_toolchains",
            REFUSED="none",
        )
        assert done.returncode == 0, done.stderr

    assert len((tmp_path / "secrets" / "verified").read_text().splitlines()) == 8


def test_a_toolchain_whose_signature_is_refused_stops_setup_every_time(tmp_path: Path) -> None:
    for _ in range(2):
        done = bash(tmp_path, _COSIGN + "amp_lite_toolchains", REFUSED="toolchain-python")

        assert done.returncode != 0
        assert "the signature of ghcr.io/pmkdev/microbox-toolchain-python@" in done.stderr
    assert not (tmp_path / "lite" / "toolchains-verified").exists()


def test_every_built_in_toolchain_version_is_closed() -> None:
    """amp-sandbox-prepare opens a version's directory by itself: a language can have two."""
    dockerfile = (REPOSITORY / "workers/sandbox/container/Dockerfile").read_text()

    assert "chmod 0700 /opt/microbox/toolchains/*/*" in dockerfile


def test_setup_checks_the_toolchains_before_the_image_is_built() -> None:
    setup = (REPOSITORY / "setup").read_text()

    assert 0 < setup.index("\n  amp_lite_toolchains\n") < setup.index("\n  amp_lite_worker ")
