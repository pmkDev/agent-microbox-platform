"""Who may ask the RAG agent: programs on this machine, not a web page in its browser.

The rules one by one, at the HTTP interface; ``test_web_page.py`` asks a real browser.
"""

import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import httpx2
import pytest
from amp_conformance import serve_asgi
from amp_rag_agent.agent import RagAgent
from amp_rag_agent.app import create_app
from amp_rag_agent.testing import AskedAgent
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[3]
JSON = "application/json"
QUESTION = {"question": "What does a data engineer earn?", "session": "chat-0001"}
Headers = list[tuple[str, str]]


@pytest.fixture
def agent() -> AskedAgent:
    return AskedAgent()


@pytest.fixture
def client(agent: AskedAgent) -> Iterator[TestClient]:
    app = create_app(cast(RagAgent, agent))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def _host(*hosts: str) -> Headers:
    return [("Host", host) for host in hosts]


#: Requests that differ from an accepted one in a single header.
REFUSED = [
    pytest.param([("Origin", "https://page.example")], "from_web_page", id="origin"),
    pytest.param([("Origin", "null")], "from_web_page", id="origin-withheld"),
    pytest.param([("Origin", "http://127.0.0.1")], "from_web_page", id="origin-loopback"),
    pytest.param([("Sec-Fetch-Site", "cross-site")], "from_web_page", id="cross-site"),
    pytest.param([("Sec-Fetch-Site", "same-origin")], "from_web_page", id="same-origin"),
    pytest.param(_host("page.example"), "unknown_host", id="other-host"),
    pytest.param(_host("127.0.0.1.page.example"), "unknown_host", id="loopback-as-prefix"),
    pytest.param(_host("amp-sandbox-service:8080"), "unknown_host", id="another-service"),
    pytest.param(_host("10.42.0.7:8080"), "unknown_host", id="pod-address"),
    pytest.param(_host("127.0.0.1", "page.example"), "unknown_host", id="two-hosts"),
]


@pytest.mark.parametrize(("headers", "code"), REFUSED)
def test_a_refused_question_is_not_asked(
    client: TestClient, agent: AskedAgent, headers: Headers, code: str
) -> None:
    response = client.post("/ask", json=QUESTION, headers=headers)

    assert response.status_code == 403
    error = response.json()["error"]
    assert (error["type"], error["code"]) == ("permission_error", code)
    assert agent.asked == []


@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param("text/plain", id="text"),
        pytest.param("application/x-www-form-urlencoded", id="form"),
        pytest.param("multipart/form-data; boundary=x", id="multipart"),
        pytest.param(None, id="none"),
    ],
)
def test_a_question_that_is_not_marked_as_json_is_refused(
    client: TestClient, agent: AskedAgent, content_type: str | None
) -> None:
    request = client.build_request("POST", "/ask", json=QUESTION)
    del request.headers["Content-Type"]
    if content_type is not None:
        request.headers["Content-Type"] = content_type

    response = client.send(request)

    assert response.status_code == 415
    error = response.json()["error"]
    assert (error["type"], error["code"]) == ("invalid_request_error", "wrong_content_type")
    assert agent.asked == []


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.1:18081",
        "localhost:8081",
        "[::1]:8081",
        "amp-rag-agent:8080",
        "amp-rag-agent.amp:8080",
        "amp-rag-agent.amp.svc:8080",
        "amp-rag-agent.amp.svc.cluster.local:8080",
    ],
)
def test_a_program_reaches_the_agent_by_its_loopback_and_cluster_names(
    client: TestClient, agent: AskedAgent, host: str
) -> None:
    response = client.post(
        "/ask", json=QUESTION, headers={"Host": host, "Content-Type": f"{JSON}; charset=utf-8"}
    )

    assert response.status_code == 200
    assert agent.asked == [QUESTION["question"]]


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "OPTIONS"])
@pytest.mark.parametrize("path", ["/", "/ask", "/metrics"])
def test_every_path_and_method_refuses_a_web_page(
    client: TestClient, method: str, path: str
) -> None:
    response = client.request(method, path, headers={"Origin": "https://page.example"})

    assert (response.status_code, response.json()["error"]["code"]) == (403, "from_web_page")


def test_a_web_page_gets_no_websocket(client: TestClient) -> None:
    # No route takes one today; 1008 is "policy violation".
    with (
        pytest.raises(WebSocketDisconnect) as refused,
        client.websocket_connect("/ask", headers={"Origin": "https://page.example"}),
    ):
        pass

    assert refused.value.code == 1008


def test_the_server_answers_a_web_pages_websocket_handshake_with_403(agent: AskedAgent) -> None:
    """What the page sees on the wire: the server has no WebSocket library, so the handshake
    reaches the check as a plain ``GET``."""
    handshake = {
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Origin": "https://page.example",
    }
    with serve_asgi(create_app(cast(RagAgent, agent))) as url:
        response = httpx2.get(f"{url}/ask", headers=handshake, trust_env=False)

    assert (response.status_code, response.json()["error"]["code"]) == (403, "from_web_page")


def test_the_readmes_question_is_answered(agent: AskedAgent) -> None:
    """The ``curl`` command of the repository's README, run as written but for the port."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    [command] = re.findall(r"^curl .*localhost:8081/ask.*$", readme, re.MULTILINE)

    _run_against(agent, command)

    assert len(agent.asked) == 1


def test_the_question_setup_prints_is_answered(agent: AskedAgent) -> None:
    """The ``curl`` command ``./setup`` ends with, copied from what it prints. Only the
    printing statement of ``setup`` runs here."""
    lines = (ROOT / "setup").read_text(encoding="utf-8").splitlines()
    [at] = [number for number, line in enumerate(lines) if "localhost:8081/ask" in line]
    first = next(n for n in range(at, -1, -1) if lines[n].startswith("amp_look "))
    last = next(n for n in range(at, len(lines)) if not lines[n].endswith("\\"))
    statement = "\n".join(lines[first : last + 1])
    printed = subprocess.run(  # noqa: S603
        ["bash", "-c", 'AMP_ROOT=$1; . "$AMP_ROOT/deploy/lib.sh"; eval "$2"', "setup",  # noqa: S607
         str(ROOT), statement],
        check=True, timeout=60, capture_output=True, text=True,
    ).stdout  # fmt: skip

    [command] = [line for line in printed.splitlines() if "localhost:8081/ask" in line]
    _run_against(agent, command.strip().removeprefix("look:").strip())

    assert agent.asked == [
        "Wie hoch ist das Gehalt für die Stelle Projektleiter:in Tiefbau (m/w/d) bei "
        "Kranichsand Logistik AG in Ostwaldenau?"
    ]


def _run_against(agent: AskedAgent, command: str) -> None:
    """Runs a documented command in a shell, against the agent on a port of its own."""
    with serve_asgi(create_app(cast(RagAgent, agent))) as url:
        command = command.replace("localhost:8081", url.removeprefix("http://"))
        subprocess.run(["bash", "-c", command], check=True, timeout=60, capture_output=True)  # noqa: S603, S607


@pytest.mark.parametrize(
    "script", ["setup", ".github/t2/check-monitoring.sh", ".github/t2/check-persistence.sh"]
)
def test_every_script_sends_its_question_as_json(script: str) -> None:
    lines = (ROOT / script).read_text(encoding="utf-8").splitlines()
    questions = [line for line in lines if re.search(r"localhost:[0-9]+/ask", line)]

    assert questions
    for line in questions:
        assert re.search(r"content-type: application/json", line, re.IGNORECASE), line
