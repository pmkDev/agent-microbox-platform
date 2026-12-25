"""The model path a boxed agent uses: forwarder -> PII service -> key proxy -> mock model.

The forwarder and the key proxy are their real binaries, built with cargo. The PII service
runs in process with the deployed detector and a static verifier that knows the forwarder's
dummy service-account token, the way its own T1 tests run it. The mock model records what
reached it and requires the key proxy's dummy credential.
"""

import json
import shutil
import subprocess
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from amp_conformance import serve_asgi
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.models import default_models_dir, install
from amp_pii_service.testing import (
    DUMMY_KEY,
    FORWARDER_TOKEN,
    ModelPath,
    Recorder,
    key_proxy_in_front_of,
    recording,
    static_verifier,
)

REPOSITORY = Path(__file__).resolve().parents[4]
HOST_SERVICE_NAME = "host.microsandbox.internal"
STARTUP_SECONDS = 30.0


@dataclass(frozen=True)
class RunningForwarder:
    """A forwarder for one run: its https URL, the CA its certificate chains to, its log."""

    run_id: str
    url: str
    ca: Path
    log: Path
    token: Path


#: ``start_forwarder(run_id, pii_url)``: a forwarder for ``run_id`` in front of ``pii_url``.
StartForwarder = Callable[[str, str], AbstractContextManager[RunningForwarder]]
#: ``serve_pii(upstream, **create_app_options)``: the PII service in front of ``upstream``.
ServePii = Callable[..., AbstractContextManager[str]]


def build_forwarder() -> Path:
    """Build the forwarder with cargo and return the path of its executable."""
    cargo = shutil.which("cargo")
    assert cargo is not None, "cargo is required: the forwarder is built from source"
    result = subprocess.run(  # noqa: S603 (fixed arguments, cargo from PATH)
        [cargo, "build", "--locked", "--package", "forwarder", "--message-format=json"],
        cwd=REPOSITORY,
        check=True,
        capture_output=True,
        text=True,
    )
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if (
            message.get("reason") == "compiler-artifact"
            and message.get("executable")
            and message["target"]["name"] == "forwarder"
        ):
            return Path(message["executable"])
    raise AssertionError(f"cargo built no forwarder executable:\n{result.stderr}")


def make_certificates(directory: Path) -> None:
    """A test CA (``ca.pem``) and a certificate it signed for the host-service name.

    The certificate also names 127.0.0.1, because the suite's client connects by address;
    the Rust tests prove the name alone.
    """
    openssl = shutil.which("openssl")
    assert openssl is not None, "the openssl command line tool makes the test certificates"
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]

    def run(*args: str) -> None:
        subprocess.run(  # noqa: S603 (fixed arguments, openssl from PATH)
            [openssl, *args], cwd=directory, check=True, capture_output=True
        )

    run(
        "req", "-x509", *ec, "-keyout", "ca.key", "-out", "ca.pem", "-days", "1",
        "-subj", "/CN=AMP forwarder test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign",
    )  # fmt: skip
    run("req", *ec, "-keyout", "tls.key", "-out", "tls.csr", "-subj", f"/CN={HOST_SERVICE_NAME}")
    (directory / "tls.ext").write_text(
        f"subjectAltName=DNS:{HOST_SERVICE_NAME},IP:127.0.0.1\n"
        "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n"
    )
    run(
        "x509", "-req", "-in", "tls.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-set_serial", "1", "-days", "1", "-extfile", "tls.ext", "-out", "tls.crt",
    )  # fmt: skip


def wait_until_listening(process: subprocess.Popen[bytes], log: Path) -> str:
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline:
        for line in log.read_text().splitlines():
            event = json.loads(line)
            if event.get("event") == "listening":
                return f"https://{event['addr']}"
        if process.poll() is not None:
            raise AssertionError(f"the forwarder exited: {log.read_text()}")
        time.sleep(0.05)
    raise AssertionError(f"the forwarder did not start: {log.read_text()}")


@pytest.fixture(scope="session")
def start_forwarder(tmp_path_factory: pytest.TempPathFactory) -> StartForwarder:
    """Start forwarders, each for one run, holding the forwarder's dummy token."""
    binary = build_forwarder()
    certificates = tmp_path_factory.mktemp("forwarder-tls")
    make_certificates(certificates)

    @contextmanager
    def start(run_id: str, pii_url: str) -> Generator[RunningForwarder]:
        directory = tmp_path_factory.mktemp(f"forwarder-{run_id}")
        token = directory / "token"
        token.write_text(f"{FORWARDER_TOKEN}\n")
        config = directory / "config.toml"
        config.write_text(
            f'listen = "127.0.0.1:0"\n\n'
            f'[tls]\ncertificate = "{certificates / "tls.crt"}"\n'
            f'key = "{certificates / "tls.key"}"\n\n'
            f'[pii_service]\nurl = "{pii_url}"\n\n'
            f'[token]\nfile = "{token}"\n'
        )
        log = directory / "forwarder.log"
        command = [binary, "--config", config, "--run-id", run_id, "--recorder-dir", directory]
        with log.open("wb") as sink:
            process = subprocess.Popen(command, stdout=sink, stderr=sink)  # noqa: S603 (the binary cargo just built)
        try:
            url = wait_until_listening(process, log)
            yield RunningForwarder(
                run_id=run_id, url=url, ca=certificates / "ca.pem", log=log, token=token
            )
        finally:
            process.terminate()
            process.wait(timeout=10)

    return start


@pytest.fixture(scope="session")
def detector() -> Detector:
    """The deployed detector: Presidio with the pinned spaCy models (installed on first use)."""
    models_dir = default_models_dir()
    install(models_dir)
    return PresidioDetector(models_dir)


@pytest.fixture(scope="session")
def serve_pii(detector: Detector) -> ServePii:
    """``serve_pii(upstream, **options)``: the PII service with the static test verifier."""

    @contextmanager
    def serve(upstream: str, **options: Any) -> Generator[str]:
        options.setdefault("store", InMemoryMappingStore(ttl_seconds=3600))
        options.setdefault("verifier", static_verifier())
        options.setdefault("detector", detector)
        with serve_asgi(create_pii_app(upstream_url=upstream, **options)) as url:
            yield url

    return serve


@pytest.fixture(scope="session")
def model_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ModelPath]:
    """The key proxy binary in front of the recording mock model, which needs the dummy key."""
    recorder = Recorder()
    mock = recording(create_mock_app(api_key=DUMMY_KEY), recorder)
    with (
        serve_asgi(mock) as mock_url,
        key_proxy_in_front_of(
            mock_url, REPOSITORY, tmp_path_factory.mktemp("key-proxy")
        ) as key_proxy_url,
    ):
        yield ModelPath(key_proxy_url=key_proxy_url, mock_url=mock_url, received=recorder)
