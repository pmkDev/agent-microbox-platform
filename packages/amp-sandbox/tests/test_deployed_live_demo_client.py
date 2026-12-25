"""The deployed contract test gets past Cloudflare's client check (T1).

Cloudflare refuses some clients by their signature before a request reaches the Worker:
error 1010 with status 403, for Python's default ``User-Agent`` among them. The first deploy
of the live demo failed its contract test that way. A stub plays both here: Cloudflare in
front, and the Worker's refusals behind it.
"""

import json
import os
import subprocess
import sys
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

DEPLOYED_TEST = Path(__file__).with_name("deployed_live_demo.py")


class _CloudflareThenWorker(BaseHTTPRequestHandler):
    run_answer: ClassVar[tuple[int, str]] = (403, "turnstile")

    def _answer(self, worker_status: int, worker_error: str) -> None:
        self.rfile.read(int(self.headers.get("content-length", "0")))
        if self.headers.get("user-agent", "").startswith("Python-urllib/"):
            status, body = 403, b"error code: 1010"
        else:
            status, body = worker_status, json.dumps({"error": worker_error}).encode()
        self.send_response(status)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._answer(401, "unauthorized")

    def do_POST(self) -> None:
        # The sandbox API refuses what this stub cannot start; the page's API asks for Turnstile.
        if self.path == "/v1/sandboxes":
            self._answer(422, "the stub starts no sandbox")
        else:
            self._answer(*self.run_answer)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def deployed() -> Generator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CloudflareThenWorker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def run_deployed_test(url: str, name: str) -> str:
    result = subprocess.run(  # noqa: S603 - pytest on this repository's own test
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"{DEPLOYED_TEST}",
            "-k",
            name,
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "AMP_LIVE_DEMO_URL": url,
            "AMP_LIVE_DEMO_API_TOKEN": "dummy-worker-token-0000",
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
        },
    )
    return result.stdout


def test_the_page_checks_reach_the_worker(deployed: str) -> None:
    output = run_deployed_test(deployed, "without_its_token or without_turnstile")
    assert "2 passed" in output, output


def test_the_container_backend_reaches_the_worker(deployed: str) -> None:
    output = run_deployed_test(deployed, "forbidden_host_is_blocked")
    assert "the stub starts no sandbox" in output, output


@pytest.mark.parametrize(
    ("answer", "accepted"),
    [((403, "turnstile"), True), ((503, "stopped"), True), ((503, "busy"), False)],
)
def test_only_a_refusal_before_the_run_counts(
    deployed: str, monkeypatch: pytest.MonkeyPatch, answer: tuple[int, str], accepted: bool
) -> None:
    """The Worker says "busy" only after Turnstile passed: then the check did not hold."""
    monkeypatch.setattr(_CloudflareThenWorker, "run_answer", answer)
    output = run_deployed_test(deployed, "without_turnstile")
    assert ("1 passed" if accepted else "1 failed") in output, output
