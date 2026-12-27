"""How ``./setup`` downloads its pinned tools (``amp_fetch`` in deploy/lib.sh) from a host
that is out for a moment (issue #183)."""

import hashlib
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[3] / "deploy" / "lib.sh"
TOOL = b"the pinned tool\n"
#: As an answer: the host is silent for this long, then closes the connection.
SILENT = 0
SILENT_S = 40


@dataclass
class Host:
    """A download host that gives these answers first, then the file."""

    first: list[int]
    url: str = ""
    requests: list[str] = field(default_factory=lambda: [])


@pytest.fixture
def host() -> Generator[Callable[..., Host]]:
    servers: list[ThreadingHTTPServer] = []
    over = threading.Event()

    def serve(*first: int) -> Host:
        it = Host(list(first))

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                it.requests.append(self.path)
                status = it.first.pop(0) if it.first else 200
                if status == SILENT:
                    over.wait(SILENT_S)
                    self.close_connection = True
                    return
                body = TOOL if status == 200 else b""
                self.send_response(status)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        it.url = f"http://127.0.0.1:{server.server_port}/tool"
        return it

    yield serve
    over.set()
    for server in servers:
        server.shutdown()
        server.server_close()


def fetch(url: str, file: Path, content: bytes = TOOL) -> subprocess.CompletedProcess[str]:
    script = f'set -euo pipefail; . "{LIB}"; amp_fetch "$1" "$2" "$3"'
    return subprocess.run(  # noqa: S603 - bash with this test's own script
        ["bash", "-c", script, "bash", url, str(file), hashlib.sha256(content).hexdigest()],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(file.parent),
            "AMP_ROOT": str(LIB.parents[1]),
            "no_proxy": "*",
        },
    )


def test_a_download_goes_on_after_an_outage_of_some_seconds(
    host: Callable[..., Host], tmp_path: Path
) -> None:
    it = host(503, 503, 503, 503)

    done = fetch(it.url, tmp_path / "tool")

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "tool").read_bytes() == TOOL


def test_a_download_leaves_a_host_that_does_not_answer_and_asks_again(
    host: Callable[..., Host], tmp_path: Path
) -> None:
    it = host(SILENT)

    done = fetch(it.url, tmp_path / "tool")

    assert done.returncode == 0, done.stderr
    assert len(it.requests) == 2


def test_a_download_waits_for_a_host_that_refuses_connections_for_a_moment(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    (tmp_path / "www").mkdir()
    (tmp_path / "www" / "tool").write_bytes(TOOL)
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path / "www"))
    servers: list[ThreadingHTTPServer] = []

    def start() -> None:
        servers.append(ThreadingHTTPServer(("127.0.0.1", port), handler))
        threading.Thread(target=servers[0].serve_forever, daemon=True).start()

    timer = threading.Timer(2, start)
    timer.start()
    done = fetch(f"http://127.0.0.1:{port}/tool", tmp_path / "tool")
    timer.join()
    servers[0].shutdown()
    servers[0].server_close()

    assert "Failed to connect" in done.stderr
    assert done.returncode == 0, done.stderr


def test_a_missing_file_fails_at_once(host: Callable[..., Host], tmp_path: Path) -> None:
    it = host(*[404] * 9)
    began = time.monotonic()

    done = fetch(it.url, tmp_path / "tool")

    assert done.returncode != 0
    assert f"cannot download {it.url}" in done.stderr
    assert len(it.requests) == 1
    assert time.monotonic() - began < 5


def test_other_bytes_than_the_pinned_ones_are_refused(
    host: Callable[..., Host], tmp_path: Path
) -> None:
    done = fetch(host().url, tmp_path / "tool", b"another tool\n")

    assert done.returncode != 0
    assert "does not match its pinned SHA-256" in done.stderr
    assert not (tmp_path / "tool").exists()
