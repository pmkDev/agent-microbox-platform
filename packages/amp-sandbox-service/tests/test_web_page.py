"""A page in a real browser cannot use the run interface through a loopback port.

The service listens on a loopback port, as behind ``kubectl port-forward``. Chromium
(Playwright) opens pages of other origins, which send it requests the ways a page can. The
test looks at the service: what arrived, how it was answered, and what it did.

The browser is this machine's Playwright if it has one, otherwise the image that also
renders the evidence. With neither the test fails; it is never skipped.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from amp_cli.evidence import PLAYWRIGHT_IMAGE
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = "packages/amp-sandbox-service/tests/web_page.cjs"
#: The locked Playwright package, of the image's version (docs/evidence/playwright).
PACKAGE = "docs/evidence/playwright"
Attempts = dict[str, dict[str, str]]


def browser_command() -> list[str]:
    """What runs the script with a browser: ``node`` here, or in the pinned image."""
    has_browser = (
        "process.exit(require('fs').existsSync(require('playwright').chromium.executablePath())"
        " ? 0 : 1)"
    )
    node = shutil.which("node")
    if node and subprocess.run([node, "-e", has_browser], capture_output=True).returncode == 0:  # noqa: S603
        return [node, str(ROOT / SCRIPT)]
    docker = shutil.which("docker")
    assert docker, "this test needs a browser: Playwright with Chromium, or Docker"
    inside = (
        f"mkdir /tmp/playwright && cp {PACKAGE}/package*.json /tmp/playwright && "
        "npm ci --prefix /tmp/playwright --ignore-scripts --no-audit --no-fund >/dev/null && "
        f'NODE_PATH=/tmp/playwright/node_modules exec node {SCRIPT} "$1"'
    )
    return [
        docker, "run", "--rm", "--ipc=host", "--network", "host",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--env", "HOME=/tmp", "--env", "npm_config_cache=/tmp/.npm",
        "--volume", f"{ROOT}:/work:ro", "--workdir", "/work",
        PLAYWRIGHT_IMAGE, "sh", "-c", inside, "sh",
    ]  # fmt: skip


class Watched:
    """The service, and what it answered to each attempt. It also serves an empty page, for
    the page whose name leads to the service's own port (DNS rebinding)."""

    def __init__(self, service: ASGIApp) -> None:
        self.service = service
        self.answers: dict[str, tuple[int, object]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.service(scope, receive, send)
            return
        request = Request(scope)
        if request.url.path == "/page":
            await HTMLResponse("<!doctype html><title>page</title>")(scope, receive, send)
            return
        status, body = 0, b""

        async def record(message: Message) -> None:
            nonlocal status, body
            status = message.get("status", status)
            body += message.get("body", b"")
            await send(message)

        await self.service(scope, receive, record)
        if attempt := request.query_params.get("attempt"):
            answer: object = json.loads(body)
            self.answers[attempt] = (
                status,
                answer.get("code") if isinstance(answer, dict) else answer,  # pyright: ignore[reportUnknownMemberType]
            )


class Web:
    """The service behind a loopback port, and pages of other origins in a browser."""

    def __init__(self, service: Watched, port: int, other_port: int) -> None:
        self.service = service
        self.url = f"http://127.0.0.1:{port}"
        self.pages = {
            # Another port of the same address: another origin, yet the same site.
            "other-port": {"url": f"http://127.0.0.1:{other_port}/page", "service": self.url},
            "other-site": {"url": f"http://page.example:{other_port}/page", "service": self.url},
            # The page's own name leads to the service: to the browser, one origin.
            "rebound-name": {
                "url": f"http://page.example:{port}/page",
                "service": f"http://page.example:{port}",
            },
        }

    def send(self, attempts: Attempts) -> dict[str, tuple[int, object]]:
        """Every page sends every attempt; the service's answers by page and attempt."""
        self.service.answers.clear()
        config = json.dumps({"pages": self.pages, "attempts": attempts})
        done = subprocess.run(  # noqa: S603
            [*browser_command(), config], capture_output=True, text=True, timeout=300, check=False
        )
        assert done.returncode == 0, done.stderr
        # Each request reached the service: it is the service that refuses, not the browser.
        assert set(self.service.answers) == {f"{p}/{a}" for p in self.pages for a in attempts}
        return self.service.answers


def refused(answers: dict[str, tuple[int, object]]) -> bool:
    """Whether each request was. Only the host name gives away a page that reads from what
    the browser takes for its own origin: such a request has no ``Origin``."""
    return all(
        answer == (403, "unknown_host" if name == "rebound-name/read" else "from_web_page")
        for name, answer in answers.items()
    )


@pytest.fixture
def web(agents_file: Path, backend: FakeBackend, serve: Callable[[ASGIApp], int]) -> Web:
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    service = Watched(app)
    return Web(service, serve(service), serve(Watched(app_without_service)))


async def app_without_service(scope: Scope, receive: Receive, send: Send) -> None:
    """The other origin: it has the page and nothing else."""
    raise AssertionError(scope)


def test_a_page_of_another_origin_can_start_no_run_and_read_none(
    web: Web, body: dict[str, object]
) -> None:
    started = json.dumps(body)
    answers = web.send(
        {
            "text": {"how": "text", "path": "/v1/runs", "body": started},
            "json": {"how": "json", "path": "/v1/runs", "body": started},
            "form": {"how": "form", "path": "/v1/runs", "body": started[:-2] + '#="}'},
            "read": {"how": "get", "path": "/v1/runs", "body": ""},
        }
    )

    assert httpx2.get(f"{web.url}/v1/runs").json() == []
    assert refused(answers), answers


def test_a_page_of_another_origin_can_release_no_kill(web: Web, body: dict[str, object]) -> None:
    httpx2.post(f"{web.url}/v1/kill").raise_for_status()

    answers = web.send(
        {
            "text": {"how": "text", "path": "/v1/kill/release", "body": ""},
            "form": {"how": "form", "path": "/v1/kill/release", "body": "a=b"},
        }
    )

    still_killed = httpx2.post(f"{web.url}/v1/runs", json=body)
    assert still_killed.json().get("code") == "platform_killed", answers
    assert refused(answers), answers
