"""A page in a real browser cannot ask the RAG agent through a loopback port.

The agent listens on a loopback port, as behind ``kubectl port-forward``. Chromium
(Playwright) opens pages of other origins, which send ``POST /ask`` the ways a page can. The
test looks at the agent: what arrived, how it was answered, and what was asked. The pages'
script is the one that tries the run interface the same way (``amp-sandbox-service``).

The browser is this machine's Playwright if it has one, otherwise the image that also
renders the evidence. With neither the test fails; it is never skipped.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import cast

from amp_cli.evidence import PLAYWRIGHT_IMAGE
from amp_conformance import serve_asgi
from amp_rag_agent.agent import RagAgent
from amp_rag_agent.app import create_app
from amp_rag_agent.testing import AskedAgent
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = "packages/amp-sandbox-service/tests/web_page.cjs"
#: The locked Playwright package, of the image's version (docs/evidence/playwright).
PACKAGE = "docs/evidence/playwright"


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
    """The RAG agent, and what it answered to each attempt. It also serves an empty page, for
    the page whose name leads to the agent's own port (DNS rebinding)."""

    def __init__(self, agent: ASGIApp) -> None:
        self.agent = agent
        self.answers: dict[str, tuple[int, object]] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.agent(scope, receive, send)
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

        await self.agent(scope, receive, record)
        if attempt := request.query_params.get("attempt"):
            # Only a refusal of a caller has a code; a preflight may be answered in text.
            code = None
            if body.startswith(b"{"):
                error = cast(dict[str, dict[str, object]], json.loads(body)).get("error", {})
                code = error.get("code")
            self.answers[attempt] = (status, code)


async def other_origin(scope: Scope, receive: Receive, send: Send) -> None:
    """The other origin: whatever is asked of it, it answers with the empty page."""
    await HTMLResponse("<!doctype html><title>page</title>")(scope, receive, send)


def test_a_page_of_another_origin_can_ask_nothing() -> None:
    agent = AskedAgent()
    service = Watched(create_app(cast(RagAgent, agent)))
    # The last field's value ends in the "=" a form puts between a name and a value.
    question = json.dumps({"session": "a-page", "question": "What does this cost?"})
    attempts = {
        "text": {"how": "text", "path": "/ask", "body": question},
        "json": {"how": "json", "path": "/ask", "body": question},
        "form": {"how": "form", "path": "/ask", "body": question[:-2] + '#="}'},
    }

    with serve_asgi(service) as url, serve_asgi(other_origin) as other_url:
        port, other_port = url.rsplit(":", 1)[1], other_url.rsplit(":", 1)[1]
        pages = {
            # Another port of the same address: another origin, yet the same site.
            "other-port": {"url": f"{other_url}/page", "service": url},
            "other-site": {"url": f"http://page.example:{other_port}/page", "service": url},
            # The page's own name leads to the agent: to the browser, one origin.
            "rebound-name": {
                "url": f"http://page.example:{port}/page",
                "service": f"http://page.example:{port}",
            },
        }
        config = json.dumps({"pages": pages, "attempts": attempts})
        done = subprocess.run(  # noqa: S603
            [*browser_command(), config], capture_output=True, text=True, timeout=300, check=False
        )
    assert done.returncode == 0, done.stderr

    assert agent.asked == []
    # Each request reached the agent: it is the agent that refuses, not the browser.
    assert service.answers == {
        f"{page}/{attempt}": (403, "from_web_page") for page in pages for attempt in attempts
    }
