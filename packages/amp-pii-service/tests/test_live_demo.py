"""The PII service as the live demo runs it on Cloudflare Containers (docs/live-demo.md).

There is no Kubernetes there: the one caller is the demo's Worker, with a token it made at
container start (``--worker-token-env``), and the upstream is the Worker's model handler
behind Cloudflare's HTTPS interception (``--upstream-ca-file``). Scenario (c) must store no
visitor text anywhere; this module checks the PII container's own logs, on success and on
failure. The Worker's sinks are checked by ``workers/sandbox/test/demo-canary.test.ts``.
"""

import asyncio
import contextlib
import io
import json
import ssl
import subprocess
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from amp_common.logs import JsonLogger
from amp_pii_service.auth import SharedTokenVerifier
from amp_pii_service.detection import Detector
from amp_pii_service.models import default_models_dir
from amp_pii_service.server import build
from amp_pii_service.testing import API_VERSION, Recorder, ServePii

WORKER_TOKEN = "dummy-live-demo-worker-token-0000-0000"  # noqa: S105 - a dummy
CANARY = "canary-5b1d7e2f-visitor-text"
CANARY_EMAIL = "canary.visitor.5b1d7e2f@example.com"
CANARY_NAME = "Erika Mustermann"
TEXT = f"Please forward {CANARY} to {CANARY_NAME}, {CANARY_EMAIL}."

_DEMO_ARGS = [
    "--upstream",
    "https://api.anthropic.com",
    "--worker-token-env",
    "AMP_PII_WORKER_TOKEN",
    "--host",
    "0.0.0.0",  # noqa: S104 - as in the container, where only the Worker reaches it
    "--store",
    "memory",
    "--ttl-seconds",
    "120",
    "--models-dir",
    str(default_models_dir()),
]


def worker_headers(session: str, token: str = WORKER_TOKEN) -> dict[str, str]:
    return {
        "authorization": f"Bearer {token}",
        "x-amp-session": session,
        "anthropic-version": API_VERSION,
    }


def ask(text: str) -> dict[str, Any]:
    return {
        "model": "claude-haiku-5-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": text}],
    }


# --- Startup ----------------------------------------------------------------------------------


def test_the_demo_configuration_starts_with_the_worker_token_from_the_environment(
    detector: Detector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", WORKER_TOKEN)
    _, args, _ = build(_DEMO_ARGS)
    assert args.worker_token_env == "AMP_PII_WORKER_TOKEN"  # noqa: S105 - a variable name
    assert WORKER_TOKEN not in " ".join(_DEMO_ARGS), "the token is never on the command line"


@pytest.mark.parametrize("token", [None, "", "too-short-0000"])
def test_the_demo_configuration_refuses_to_start_without_a_strong_token(
    token: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if token is None:
        monkeypatch.delenv("AMP_PII_WORKER_TOKEN", raising=False)
    else:
        monkeypatch.setenv("AMP_PII_WORKER_TOKEN", token)
    with pytest.raises(SystemExit):
        build(_DEMO_ARGS)
    assert "at least 32 characters" in capsys.readouterr().err


def test_the_demo_configuration_names_no_service_account(
    detector: Detector, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without service accounts the Worker's token is the only way in. (Local lite mode
    # joins it to them: tests/test_lite_worker.py.)
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", WORKER_TOKEN)
    _, args, _ = build(_DEMO_ARGS)
    assert (args.forwarder_account, args.rag_agent_account) == ([], [])
    assert args.worker_kind == "rag-agent"


def test_a_missing_upstream_ca_file_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AMP_PII_WORKER_TOKEN", WORKER_TOKEN)
    with pytest.raises(SystemExit):
        build([*_DEMO_ARGS, "--upstream-ca-file", str(tmp_path / "missing.crt")])
    assert "--upstream-ca-file" in capsys.readouterr().err


def test_the_shared_token_verifier_accepts_only_the_worker_as_the_rag_agent() -> None:
    verifier = SharedTokenVerifier(WORKER_TOKEN)
    caller = asyncio.run(verifier.verify(WORKER_TOKEN))
    assert caller is not None
    assert (caller.principal, caller.kind) == ("live-demo-worker", "rag-agent")
    assert asyncio.run(verifier.verify(WORKER_TOKEN + "x")) is None
    assert asyncio.run(verifier.verify("")) is None


# --- The upstream's CA ------------------------------------------------------------------------


@contextlib.contextmanager
def https_echo(tmp: Path) -> Generator[tuple[str, Path]]:
    """An HTTPS upstream whose certificate a private CA signed: its URL and the CA file."""
    openssl = ["openssl"]
    ca_key, ca_crt = tmp / "ca.key", tmp / "ca.crt"
    key, csr, crt, ext = tmp / "up.key", tmp / "up.csr", tmp / "up.crt", tmp / "up.ext"
    ext.write_text("subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\n")
    for argv in (
        [*openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", ca_key,
         "-out", ca_crt, "-days", "1", "-subj", "/CN=amp-test-ca",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign"],
        [*openssl, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", csr,
         "-subj", "/CN=127.0.0.1"],
        [*openssl, "x509", "-req", "-in", csr, "-CA", ca_crt, "-CAkey", ca_key,
         "-CAcreateserial", "-out", crt, "-days", "1", "-extfile", ext],
    ):  # fmt: skip
        subprocess.run([str(part) for part in argv], check=True, capture_output=True)  # noqa: S603

    class Echo(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
            said = body["messages"][-1]["content"]
            answer = json.dumps(
                {
                    "id": "msg_ca",
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": f"Echo: {said}"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
            ).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(str(crt), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}", ca_crt
    finally:
        server.shutdown()
        server.server_close()


def test_an_https_upstream_is_trusted_through_the_given_ca_only(
    serve_pii: ServePii, tmp_path: Path
) -> None:
    verifier = SharedTokenVerifier(WORKER_TOKEN)
    with https_echo(tmp_path) as (upstream, ca_file):
        with serve_pii(upstream, verifier=verifier, upstream_ca_file=ca_file) as pii:
            trusted = httpx.post(
                f"{pii}/v1/messages", headers=worker_headers("ca-1"), json=ask("hello"), timeout=30
            )
        with serve_pii(upstream, verifier=verifier) as pii:
            public_only = httpx.post(
                f"{pii}/v1/messages", headers=worker_headers("ca-2"), json=ask("hello"), timeout=30
            )
    assert trusted.status_code == 200, trusted.text
    assert trusted.json()["content"][0]["text"] == "Echo: hello"
    assert public_only.status_code == 502, "a certificate of a CA it was not given is refused"


# --- No visitor text in the logs --------------------------------------------------------------


def test_scenario_c_leaves_no_visitor_text_in_the_pii_containers_logs(
    echo_upstream: tuple[str, Recorder], serve_pii: ServePii
) -> None:
    upstream, received = echo_upstream
    stream = io.StringIO()
    verifier = SharedTokenVerifier(WORKER_TOKEN)
    with serve_pii(upstream, verifier=verifier, logger=JsonLogger(stream, service="pii")) as pii:
        seen = httpx.post(
            f"{pii}/amp/v1/pseudonymize",
            headers=worker_headers("run-canary"),
            json={"texts": [TEXT]},
            timeout=30,
        )
        answer = httpx.post(
            f"{pii}/v1/messages", headers=worker_headers("run-canary"), json=ask(TEXT), timeout=30
        )
        # Failure paths: an upstream error that repeats the text, a wrong token.
        failed = httpx.post(
            f"{pii}/v1/messages",
            headers=worker_headers("run-canary"),
            json=ask(f"Fail: {TEXT}"),
            timeout=30,
        )
        refused = httpx.post(
            f"{pii}/v1/messages",
            headers=worker_headers("run-canary", token="dummy-wrong-token-0000"),  # noqa: S106
            json=ask(TEXT),
            timeout=30,
        )
    with serve_pii(
        "http://127.0.0.1:9", verifier=verifier, logger=JsonLogger(stream, service="pii")
    ) as pii:
        unreachable = httpx.post(
            f"{pii}/v1/messages", headers=worker_headers("run-canary"), json=ask(TEXT), timeout=30
        )

    # Positive controls: the canary went through, and the model saw no personal data.
    assert seen.status_code == 200
    assert CANARY in seen.json()["texts"][0]
    assert CANARY_EMAIL not in seen.json()["texts"][0]
    assert seen.json()["counts"].get("EMAIL_ADDRESS") == 1
    assert answer.status_code == 200
    assert CANARY_EMAIL in answer.json()["content"][0]["text"], "re-identified for the visitor"
    assert CANARY in received.text()
    assert CANARY_EMAIL not in received.text()
    assert (failed.status_code, refused.status_code, unreachable.status_code) == (400, 401, 502)

    log = stream.getvalue()
    assert log.count("\n") >= 5, "the service did log every call"
    for fragment in (CANARY, CANARY_EMAIL, CANARY_NAME, "5b1d7e2f", WORKER_TOKEN):
        assert fragment not in log, f"the PII container's log holds {fragment!r}"
