"""T2 on the reference machine: the real-model suite against Ollama on the GPU.

The chain is the deployed one, as a run's model call takes it: the forwarder (its real
binary, on the host) -> the PII service in k3s (through a port-forward, with a forwarder
token it checks with TokenReview) -> the key proxy in k3s -> Ollama on the host, through
the key proxy's NetworkPolicy. Each case is compared with the same request sent to
Ollama directly.

It needs ./setup --upstream ollama on a machine with an NVIDIA GPU, so GitHub's runners
cannot run it, and the default test run leaves it out (marker ``reference_machine``). Run
it explicitly (docs/setup.md, The Ollama option), from the repository root:

    uv run --locked pytest -m reference_machine \\
      crates/forwarder/tests/conformance/test_ollama_reference.py

Invoked so, it fails, and never skips, when the platform or Ollama is not there.
"""

import json
import os
import re
import shlex
import ssl
import subprocess
import time
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from amp_conformance import HopChain, RealModelSuite, ask, real_model_cases

from .conftest import build_forwarder, make_certificates, wait_until_listening
from .test_forwarder_conformance import agent_headers
from .test_ollama_chain import pinned_model

pytestmark = pytest.mark.reference_machine

MODEL = pinned_model()
# A real model on a GPU, the first call of which also loads it.
TIMEOUT_SECONDS = 600.0
PORT_FORWARD_SECONDS = 30.0


def kubectl() -> list[str]:
    """``$KUBECTL`` (default ``k3s kubectl``)."""
    return shlex.split(os.environ.get("KUBECTL", "k3s kubectl"))


def kube_environment() -> dict[str, str]:
    """The environment with ``KUBECONFIG`` defaulting to setup's copy of it."""
    state = os.environ.get("AMP_STATE_DIR") or str(
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "amp"
    )
    return {"KUBECONFIG": str(Path(state) / "kubeconfig"), **os.environ}


def run_kubectl(*args: str) -> str:
    result = subprocess.run(  # noqa: S603 (kubectl from $KUBECTL, fixed arguments)
        [*kubectl(), *args], capture_output=True, text=True, env=kube_environment(), check=False
    )
    if result.returncode != 0:
        pytest.fail(
            f"kubectl {' '.join(args)} failed; is the platform set up (./setup --upstream "
            f"ollama)?\n{result.stderr}"
        )
    return result.stdout


@pytest.fixture(scope="module")
def ollama_url() -> str:
    """Ollama as the deployed key proxy calls it, which must answer and have the model."""
    configmap = ["configmap", "amp-key-proxy", "--namespace", "amp"]
    config = tomllib.loads(
        run_kubectl("get", *configmap, "--output", "jsonpath={.data.config\\.toml}")
    )
    upstream = config["upstream"]
    if upstream["name"] != "ollama":
        pytest.fail(
            f"the key proxy's upstream is {upstream['name']!r}: run ./setup --upstream ollama"
        )
    url = str(upstream["url"])
    try:
        tags = httpx.get(f"{url}/api/tags", timeout=10).json()
    except (httpx.HTTPError, ValueError) as error:
        pytest.fail(f"Ollama does not answer at {url}: {error}")
    names = {model["name"] for model in tags.get("models", [])}
    if MODEL not in names:
        pytest.fail(f"Ollama at {url} does not have {MODEL} (it has {sorted(names)})")
    # The first call loads the model onto the GPU; it does not count against a case.
    warm = httpx.post(
        f"{url}/v1/messages",
        json=ask("Say hello.", model=MODEL, max_tokens=64),
        headers={"anthropic-version": "2023-06-01"},
        timeout=TIMEOUT_SECONDS,
    )
    assert warm.status_code == 200, warm.text
    return url


@pytest.fixture(scope="module")
def pii_url() -> Iterator[str]:
    """The deployed PII service, through a port-forward from this machine."""
    process = subprocess.Popen(  # noqa: S603 (kubectl from $KUBECTL, fixed arguments)
        [*kubectl(), "port-forward", "--namespace", "amp", "svc/amp-pii-service", ":8080"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=kube_environment(),
    )
    assert process.stdout is not None
    deadline = time.monotonic() + PORT_FORWARD_SECONDS
    port = None
    while port is None and time.monotonic() < deadline:
        line = process.stdout.readline()
        if not line and process.poll() is not None:
            break
        found = re.match(r"Forwarding from 127\.0\.0\.1:(\d+)", line)
        port = found.group(1) if found else None
    try:
        if port is None:
            pytest.fail("cannot port-forward to the PII service (svc/amp-pii-service in amp)")
        yield f"http://127.0.0.1:{port}"
    finally:
        process.terminate()
        process.wait(timeout=10)


@dataclass(frozen=True)
class Forwarder:
    url: str
    ca: Path


@pytest.fixture(scope="module")
def forwarder(pii_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Forwarder]:
    """The forwarder binary for one run, holding a real forwarder token for the PII service."""
    binary = build_forwarder()
    directory = tmp_path_factory.mktemp("forwarder-reference")
    make_certificates(directory)
    token = directory / "token"
    account = ["forwarder", "--namespace", "amp-runs", "--audience", "amp-pii-service"]
    token.write_text(run_kubectl("create", "token", *account, "--duration", "1h"))
    token.chmod(0o600)
    config = directory / "config.toml"
    config.write_text(
        f'listen = "127.0.0.1:0"\n\n'
        f'[tls]\ncertificate = "{directory / "tls.crt"}"\nkey = "{directory / "tls.key"}"\n\n'
        f'[pii_service]\nurl = "{pii_url}"\n\n'
        f'[token]\nfile = "{token}"\n'
    )
    log = directory / "forwarder.log"
    with log.open("wb") as sink:
        process = subprocess.Popen(  # noqa: S603 (the binary cargo just built)
            [
                *(binary, "--config", config, "--run-id", "run-ollama-reference"),
                *("--recorder-dir", directory),
            ],
            stdout=sink,
            stderr=sink,
        )
    try:
        yield Forwarder(url=wait_until_listening(process, log), ca=directory / "ca.pem")
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture(scope="module")
def chain(forwarder: Forwarder, ollama_url: str) -> HopChain:
    return HopChain(
        name="forwarder -> PII service -> key proxy -> Ollama (deployed)",
        entry_url=forwarder.url,
        upstream_url=ollama_url,
        entry_headers=agent_headers(),
        upstream_headers={"anthropic-version": "2023-06-01"},
        entry_ca=forwarder.ca,
        timeout=TIMEOUT_SECONDS,
    )


class TestOllamaReference(RealModelSuite):
    cases = real_model_cases(MODEL)

    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, chain: HopChain) -> HopChain:
        return chain


def test_count_tokens_is_refused_before_ollama(chain: HopChain) -> None:
    assert chain.entry_ca is not None
    verify = ssl.create_default_context(cafile=str(chain.entry_ca))
    body = {"model": MODEL, "messages": [{"role": "user", "content": "How many tokens?"}]}
    with httpx.Client(
        base_url=chain.entry_url, headers=dict(chain.entry_headers), verify=verify, timeout=60
    ) as client:
        answer = client.post("/v1/messages/count_tokens", json=body)

    assert answer.status_code == 404, answer.text
    assert answer.json()["error"]["type"] == "not_found_error", json.dumps(answer.json())
