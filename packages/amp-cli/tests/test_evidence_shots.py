"""The shot of a page that never stops asking its server (issue #180), in a real browser.

Langfuse's pages are like that now and then. The browser is this machine's Playwright if it
has one, otherwise the pinned image that also renders the evidence. With neither the test
fails; it is never skipped.
"""

import json
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from amp_cli.testing import browser_command

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = "packages/amp-cli/tests/settled_page.cjs"

# Asks its server until it says that the page is complete, or for ever.
PAGE = b"""<!doctype html><title>page</title><p>loading</p><script>
const ask = async () => {
  const done = (await (await fetch("/more")).text()) === "done";
  if (done) document.querySelector("p").textContent = "complete";
  else setTimeout(ask, 50);
};
ask();
</script>"""


@pytest.fixture
def page() -> Generator[Callable[[float | None], str]]:
    """``page(busy_s)``: the address of a page that asks its server for that long; None is
    for ever."""
    servers: list[ThreadingHTTPServer] = []

    def serve(busy_s: float | None) -> str:
        first: list[float] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = PAGE
                if self.path == "/more":
                    first.append(time.monotonic())
                    busy = busy_s is None or time.monotonic() - first[0] < busy_s
                    body = b"wait" if busy else b"done"
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}/"

    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


def shoot(url: str, ms: int) -> str:
    done = subprocess.run(  # noqa: S603
        [*browser_command(ROOT, SCRIPT), json.dumps({"url": url, "ms": ms})],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_page_that_never_gets_quiet_is_shot_all_the_same(
    page: Callable[[float | None], str],
) -> None:
    out = shoot(page(None), 1500)

    assert "is not quiet after 1.5 s" in out
    assert "shot: " in out


def test_a_page_that_gets_quiet_is_shot_when_it_is_complete(
    page: Callable[[float | None], str],
) -> None:
    out = shoot(page(1), 30_000)

    assert "text: complete" in out
    assert "not quiet" not in out
