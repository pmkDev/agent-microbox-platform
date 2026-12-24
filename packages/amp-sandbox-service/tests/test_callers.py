"""Who may use the run interface: programs on this machine, not a web page in its browser.

The rules one by one, at the HTTP interface; ``test_web_page.py`` asks a real browser.
"""

from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from amp_common.callers import Refusal
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.interface import ErrorCode
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient
from starlette.types import ASGIApp

JSON = "application/json"
Headers = list[tuple[str, str]]


def _host(*hosts: str) -> Headers:
    return [("Host", host) for host in hosts]


#: Requests that differ from an accepted one in a single header.
REFUSED = [
    pytest.param([("Origin", "https://page.example")], "from_web_page", id="origin"),
    pytest.param([("Origin", "null")], "from_web_page", id="origin-withheld"),
    pytest.param([("Origin", "")], "from_web_page", id="origin-empty"),
    pytest.param([("Origin", "http://127.0.0.1")], "from_web_page", id="origin-loopback"),
    pytest.param([("Sec-Fetch-Site", "cross-site")], "from_web_page", id="cross-site"),
    pytest.param([("Sec-Fetch-Site", "same-site")], "from_web_page", id="same-site"),
    pytest.param([("Sec-Fetch-Site", "same-origin")], "from_web_page", id="same-origin"),
    pytest.param(_host("page.example"), "unknown_host", id="other-host"),
    pytest.param(_host("page.example:8080"), "unknown_host", id="other-host-with-port"),
    pytest.param(_host("127.0.0.1.page.example"), "unknown_host", id="loopback-as-prefix"),
    pytest.param(_host("page-localhost"), "unknown_host", id="loopback-as-suffix"),
    pytest.param(_host("localhost:80@page.example"), "unknown_host", id="not-a-port"),
    pytest.param(_host("amp-sandbox-service.example"), "unknown_host", id="service-elsewhere"),
    pytest.param(_host("10.42.0.7:8080"), "unknown_host", id="pod-address"),
    pytest.param(_host(""), "unknown_host", id="empty-host"),
    pytest.param(_host("127.0.0.1", "page.example"), "unknown_host", id="two-hosts"),
]


@pytest.mark.parametrize(("headers", "code"), REFUSED)
def test_a_refused_request_starts_no_run(
    client: TestClient,
    backend: FakeBackend,
    body: dict[str, object],
    headers: Headers,
    code: str,
) -> None:
    response = client.post("/v1/runs", json=body, headers=headers)

    assert (response.status_code, response.json()["code"]) == (403, code)
    assert client.get("/v1/runs").json() == []
    assert backend.live() == frozenset()


@pytest.mark.parametrize(("headers", "code"), REFUSED)
def test_a_refused_request_releases_no_kill(
    client: TestClient, body: dict[str, object], headers: Headers, code: str
) -> None:
    client.post("/v1/kill")

    response = client.post("/v1/kill/release", headers=headers)

    assert (response.status_code, response.json()["code"]) == (403, code)
    assert client.post("/v1/runs", json=body).json()["code"] == "platform_killed"


@pytest.mark.parametrize(("headers", "code"), REFUSED)
def test_a_refused_request_reads_nothing_and_ends_nothing(
    client: TestClient, body: dict[str, object], headers: Headers, code: str
) -> None:
    run_id = client.post("/v1/runs", json={**body, "task": "sleep 60"}).json()["run_id"]

    for method, path in (("GET", "/v1/runs"), ("GET", f"/v1/runs/{run_id}"), ("POST", "/v1/kill")):
        response = client.request(method, path, headers=headers)
        assert (response.status_code, response.json()["code"]) == (403, code)
        assert run_id not in response.text
    assert client.get(f"/v1/runs/{run_id}").json()["status"] == "running"


@pytest.mark.parametrize("path", ["/", "/runs", "/v2/runs", "/v1/no-such-operation"])
@pytest.mark.parametrize(
    ("header", "status", "code"),
    [
        pytest.param({"Origin": "https://page.example"}, 403, "from_web_page", id="origin"),
        pytest.param({"Host": "page.example"}, 403, "unknown_host", id="other-host"),
        pytest.param({"Content-Type": "text/plain"}, 415, "wrong_content_type", id="text-body"),
    ],
)
def test_a_path_that_is_no_operation_refuses_the_caller_first(
    client: TestClient, path: str, header: dict[str, str], status: int, code: str
) -> None:
    response = client.post(path, content=b"{}", headers={"Content-Type": JSON, **header})

    assert (response.status_code, response.json()["code"]) == (status, code)


@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param("text/plain", id="text"),
        pytest.param("application/x-www-form-urlencoded", id="form"),
        pytest.param("multipart/form-data; boundary=x", id="multipart"),
        pytest.param("text/plain; x=application/json", id="json-as-a-parameter"),
        pytest.param("application/jsonl", id="longer-name"),
        pytest.param("", id="empty"),
        pytest.param(None, id="none"),
    ],
)
def test_a_body_that_is_not_marked_as_json_is_refused(
    client: TestClient, body: dict[str, object], content_type: str | None
) -> None:
    run = client.build_request("POST", "/v1/runs", json=body)
    release = client.build_request("POST", "/v1/kill/release", json={})
    for request in (run, release):
        del request.headers["Content-Type"]
        if content_type is not None:
            request.headers["Content-Type"] = content_type
    answers = [client.send(run)]
    assert client.get("/v1/runs").json() == []
    client.post("/v1/kill")
    answers.append(client.send(release))

    for answer in answers:
        assert (answer.status_code, answer.json()["code"]) == (415, "wrong_content_type")
    assert client.post("/v1/runs", json=body).json()["code"] == "platform_killed"


def test_a_body_sent_in_chunks_needs_the_content_type_too(client: TestClient) -> None:
    response = client.post("/v1/kill/release", content=iter([b"x"]))

    assert (response.status_code, response.json()["code"]) == (415, "wrong_content_type")


@pytest.mark.parametrize(
    "content_type", [JSON, "application/json; charset=utf-8", "Application/JSON"]
)
def test_a_body_marked_as_json_is_read(
    client: TestClient, body: dict[str, object], content_type: str
) -> None:
    response = client.post("/v1/runs", json=body, headers={"Content-Type": content_type})

    assert response.status_code == 202


def test_a_post_without_a_body_needs_no_content_type(client: TestClient) -> None:
    for path in ("/v1/kill", "/v1/kill/release"):
        request = client.build_request("POST", path)
        assert "content-type" not in request.headers
        assert client.send(request).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.1:18090",
        "localhost:8080",
        "LOCALHOST:8080",
        "[::1]:8080",
        "amp-sandbox-service:8080",
        "amp-sandbox-service.amp:8080",
        "amp-sandbox-service.amp.svc:8080",
        "amp-sandbox-service.amp.svc.cluster.local:8080",
    ],
)
def test_a_program_reaches_the_service_by_its_loopback_and_cluster_names(
    client: TestClient, body: dict[str, object], host: str
) -> None:
    response = client.post("/v1/runs", json=body, headers={"Host": host})

    assert response.status_code == 202


def test_an_address_typed_into_the_browser_is_no_web_page(client: TestClient) -> None:
    assert client.get("/v1/runs", headers={"Sec-Fetch-Site": "none"}).status_code == 200


def test_the_server_answers_a_web_pages_websocket_handshake_with_403(
    agents_file: Path,
    backend: FakeBackend,
    store: InMemoryObjectStore,
    serve: Callable[[ASGIApp], int],
) -> None:
    """What the page sees on the wire: the server has no WebSocket library, so the handshake
    reaches the check as a plain ``GET``."""
    port = serve(create_app(agents_file=agents_file, backend=backend, store=store))
    handshake = {
        "Connection": "Upgrade",
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Origin": "https://page.example",
    }

    response = httpx2.get(f"http://127.0.0.1:{port}/v1/runs", headers=handshake, trust_env=False)

    assert (response.status_code, response.json()["code"]) == (403, "from_web_page")


def test_every_refusal_of_the_shared_check_has_its_code_in_the_interface() -> None:
    for refusal in Refusal:
        code = ErrorCode[refusal.name]
        assert (code.code, code.http_status) == (refusal.code, refusal.http_status)
