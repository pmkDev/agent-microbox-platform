"""`amp run pii-round-trip`, scenario (c), through the PII service to the mock model's echo.

The PII service runs in process with the deployed detector and a static verifier for a
forwarder's dummy token; the mock model is the one ``./setup`` deploys (echo reply). The
negative cases prove the checks are not vacuous: without the PII service in the path,
or with a token it does not know, the scenario fails.
"""

import http.server
import io
import json
import os
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar

import pytest
from amp_cli.main import main
from amp_cli.scenarios import ECHO_PREFIX, PII_PLANTED, PII_TEXT
from amp_mock_model import create_app as create_mock_app
from amp_mock_model import echo_reply, serve
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.auth import Caller, StaticVerifier
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.models import default_models_dir, install

FORWARDER_TOKEN = "dummy-forwarder-token-0000"  # noqa: S105 - a dummy test token
FORWARDER = Caller(principal="system:serviceaccount:amp-runs:forwarder", kind="forwarder")


@pytest.fixture(scope="module")
def detector() -> Detector:
    models_dir = default_models_dir()
    install(models_dir)
    return PresidioDetector(models_dir)


@pytest.fixture(scope="module")
def mock_url() -> Iterator[str]:
    with serve(create_mock_app(reply=echo_reply)) as url:
        yield url


@pytest.fixture(scope="module")
def pii_url(detector: Detector, mock_url: str) -> Iterator[str]:
    app = create_pii_app(
        upstream_url=mock_url,
        detector=detector,
        store=InMemoryMappingStore(ttl_seconds=3600),
        verifier=StaticVerifier({FORWARDER_TOKEN: FORWARDER}),
    )
    with serve(app) as url:
        yield url


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text(FORWARDER_TOKEN + "\n")
    return path


def run(url: str, token_file: Path) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    argv = ["run", "pii-round-trip", "--pii-url", url, "--token-file", str(token_file)]
    code = main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_the_pii_round_trip_passes_through_the_pii_service(pii_url: str, token_file: Path) -> None:
    code, out, _ = run(pii_url, token_file)

    result = json.loads(out)
    assert code == 0, result
    assert result["passed"] is True
    assert all(check["passed"] for check in result["checks"])
    assert result["seen_by_model"] == {
        "EMAIL_ADDRESS": 1,
        "IBAN_CODE": 1,
        "PERSON": 2,
        "PHONE_NUMBER": 1,
    }


def test_the_result_holds_no_planted_value_and_no_random_tag(
    pii_url: str, token_file: Path
) -> None:
    first = json.loads(run(pii_url, token_file)[1])
    second = json.loads(run(pii_url, token_file)[1])

    assert first == second, "the evidence must be stable from run to run"
    assert not any(value in json.dumps(first, ensure_ascii=False) for value in PII_PLANTED)
    assert "[[PERSON_······]]" in first["model_received"]


def test_the_result_can_go_to_a_file_too(pii_url: str, token_file: Path, tmp_path: Path) -> None:
    result_file = tmp_path / "termination-log"
    out = io.StringIO()
    argv = ["run", "pii-round-trip", "--pii-url", pii_url, "--token-file", str(token_file)]

    code = main([*argv, "--result-file", str(result_file)], out=out, err=io.StringIO())

    assert code == 0
    assert result_file.read_text() == out.getvalue()


def test_without_the_pii_service_the_model_sees_clear_text_and_the_scenario_fails(
    mock_url: str, token_file: Path
) -> None:
    code, out, _ = run(mock_url, token_file)

    result = json.loads(out)
    assert code == 1
    assert result["passed"] is False
    failed = {check["name"] for check in result["checks"] if not check["passed"]}
    assert "the model received no planted value" in failed
    assert PII_TEXT.split(" (")[0] in result["model_received"]


def test_an_unknown_token_is_refused_and_the_scenario_fails(pii_url: str, tmp_path: Path) -> None:
    other = tmp_path / "other-token"
    other.write_text("dummy-unknown-token-0000")

    code, out, err = run(pii_url, other)

    assert code == 1
    assert out == ""
    assert "401" in err


def test_a_scenario_takes_no_run_options(token_file: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["run", "pii-round-trip", "--agent", "claude-code"], err=io.StringIO())
    assert exit_info.value.code == 2


ROOT = Path(__file__).resolve().parents[3]


def seeded_task(backend: str) -> str:
    """The task ./setup's smoke step gives its seeded run of the scenario."""
    done = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "bash",
            "-c",
            'AMP_ROOT="$1"; source "$1/deploy/scenarios.sh"; amp_scenario_task pii-round-trip "$2"',
            "-",
            str(ROOT),
            backend,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


class _Recorder(http.server.BaseHTTPRequestHandler):
    received: ClassVar[list[tuple[str, dict[str, str], bytes]]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        self.received.append((self.path, dict(self.headers.items()), body))
        self.send_response(200)
        self.send_header("content-length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args: object) -> None:
        pass


def test_the_seeded_run_sends_the_scenarios_text_as_its_model_request() -> None:
    # In full mode that request goes through the forwarder to the PII service, which counts
    # the values it detects: the run's PII detection rate (a drift signal).
    _Recorder.received = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    environment = {
        "PATH": os.environ["PATH"],
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "ANTHROPIC_API_KEY": "dummy-secret-0000",
    }
    try:
        done = subprocess.run(  # noqa: S603
            ["/bin/sh", "-c", seeded_task("microvm")], env=environment, check=False
        )
    finally:
        server.shutdown()
        server.server_close()

    assert done.returncode == 0
    [(path, headers, body)] = _Recorder.received
    assert path == "/v1/messages"
    assert headers["x-api-key"] == "dummy-secret-0000"
    message = json.loads(body)
    assert message["messages"] == [{"role": "user", "content": ECHO_PREFIX + PII_TEXT}]


def test_without_a_model_path_the_seeded_run_does_nothing() -> None:
    # The fake backend gives the agent no ANTHROPIC_BASE_URL.
    done = subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", seeded_task("fake")],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        check=False,
    )

    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
