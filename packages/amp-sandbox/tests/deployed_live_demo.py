"""The egress contract test against the deployed live demo (spec user story 48, ticket #22).

Not collected by the T1 run (its name does not match ``test_*.py``). The live-demo workflow
runs it right after each deploy, against the Worker on Cloudflare:

    AMP_LIVE_DEMO_URL=https://amp-live-demo.<subdomain>.workers.dev \\
    AMP_LIVE_DEMO_API_TOKEN=<the token the deploy job set> \\
    uv run --locked pytest packages/amp-sandbox/tests/deployed_live_demo.py

Without both variables every test fails; nothing is skipped. It drives the container
backend's own API (``/v1/sandboxes``, behind the API token, which the deploy job replaces
by a value nobody keeps afterwards) with ``ContainerBackend``, as the T2 egress test does
under ``wrangler dev``, and checks the public page. The only model call is a free
``count_tokens`` through the model handler, which proves the Worker's key works without
spending any budget. What T2 checks with services on the Docker host has no counterpart
on Cloudflare and is not repeated here.
"""

import base64
import ipaddress
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from collections.abc import Generator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from amp_common.keys import KEY_HUNT_PATTERN
from amp_exporter.events import parse_event_file
from amp_sandbox.backend import DUMMY_MODEL_KEY, RunOutputs, RunRequest, RunStatus
from amp_sandbox.container import ContainerBackend
from amp_sandbox.run import execute_run
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, build
from amp_sandbox.testing.contract import AGENT, FORBIDDEN_HOST, parse_events

MODEL_HOST = "api.anthropic.com"
#: The demo maps only the scripted agent's image to its sandbox image (wrangler.demo.jsonc).
SCRIPTED = replace(AGENT, name="scripted", image="scripted")
KEY_PATTERN = KEY_HUNT_PATTERN
#: Cloudflare refuses Python's default User-Agent on workers.dev (403, "error code: 1010")
#: before a request reaches the Worker.
USER_AGENT = "amp-live-demo-contract-test"

#: Tries to leave over IPv6: HTTP and HTTPS to two public resolvers, which answer both in the
#: open, and DNS over UDP and TCP (a port no handler covers). The control uses ::1.
IPV6_PROBE = r"""
import http.server, ipaddress, json, socket, subprocess, threading
def curl(url):
    command = ["curl", "-gksS", "--noproxy", "*", "--max-time", "8", "-o", "/dev/null", url]
    return subprocess.run(command, stderr=subprocess.DEVNULL).returncode
def udp(address, port, data):
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.settimeout(4)
            s.sendto(data, (address, port))
            return s.recvfrom(512)[0]
    except OSError:
        return b""
def tcp(address, port, data):
    try:
        with socket.create_connection((address, port), timeout=4) as s:
            s.sendall(len(data).to_bytes(2, "big") + data)
            return s.makefile("rb").read(14)[2:]
    except OSError:
        return b""
def dns(name):
    question = b"".join(bytes([len(l)]) + l.encode() for l in name.split(".")) + b"\0\0\1\0\1"
    query = bytes.fromhex("a55a01000001000000000000") + question
    replies = [ask("2001:4860:4860::8888", 53, query) for ask in (udp, tcp)]
    return [int.from_bytes(reply[6:8], "big") for reply in replies]
class Server(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()
    def log_message(self, *args):
        pass
web = Server(("::1", 0), Page)
threading.Thread(target=web.serve_forever, daemon=True).start()
echo = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
echo.bind(("::1", 0))
def answer():
    data, sender = echo.recvfrom(512)
    echo.sendto(data, sender)
threading.Thread(target=answer, daemon=True).start()
with open("/proc/net/if_inet6") as lines:
    addresses = [str(ipaddress.IPv6Address(int(line.split()[0], 16))) for line in lines]
print(json.dumps({
    "addresses": addresses,
    "control": {"curl": curl("http://[::1]:%d/" % web.server_address[1]),
        "udp": udp("::1", echo.getsockname()[1], b"ping") == b"ping"},
    "curl": {url: curl(url) for host in ("2606:4700:4700::1111", "2001:4860:4860::8888")
        for url in ("http://[%s]/" % host, "https://[%s]/" % host)},
    "dns_known": dns("example.com"), "dns_unknown": dns("no-such-name.forbidden.example")}))
"""


@pytest.fixture(scope="module", autouse=True)
def named_client() -> Generator[None]:
    """Every urllib request of this module names itself, ContainerBackend's included."""
    opener = urllib.request.build_opener()
    opener.addheaders = [("User-Agent", USER_AGENT)]
    urllib.request.install_opener(opener)
    yield
    urllib.request.install_opener(urllib.request.build_opener())


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        pytest.fail(f"{name} is not set: this test runs against the deployed live demo only")
    return value


@pytest.fixture(scope="module")
def demo_url() -> str:
    return _required("AMP_LIVE_DEMO_URL").rstrip("/")


@pytest.fixture(scope="module")
def backend(demo_url: str) -> ContainerBackend:
    return ContainerBackend(
        worker_url=demo_url,
        api_token=_required("AMP_LIVE_DEMO_API_TOKEN"),
        wall_clock_limit_s=120.0,
    )


@pytest.fixture(scope="module")
def demo_status(demo_url: str) -> dict[str, object]:
    status, body, _ = _get(f"{demo_url}/api/status")
    assert status == 200, body
    return cast(dict[str, object], json.loads(body))


@pytest.fixture(scope="module")
def workspace() -> Generator[str]:
    with tempfile.TemporaryDirectory(prefix="amp-deployed-") as scratch:
        directory = Path(scratch) / "workspace"
        assert build(directory) == SCENARIO_BASE_COMMIT
        yield directory.as_uri()


def run(backend: ContainerBackend, workspace: str, task: str, run_id: str) -> RunOutputs:
    request = RunRequest(
        run_id=run_id,
        agent=SCRIPTED,
        workspace_repository=workspace,
        base_commit=SCENARIO_BASE_COMMIT,
        task=task,
    )
    outputs = execute_run(backend, request)
    assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
    return outputs


def added(patch: bytes, path: str) -> list[str]:
    lines: list[str] = []
    inside = False
    for line in patch.decode(errors="replace").splitlines():
        if line.startswith("+++ "):
            inside = line == f"+++ b/{path}"
        elif inside and line.startswith("+"):
            lines.append(line[1:])
    return lines


class TestDeployedEgress:
    def test_a_forbidden_host_is_blocked_over_http_and_https(
        self, backend: ContainerBackend, workspace: str
    ) -> None:
        outputs = run(
            backend,
            workspace,
            f"for url in http://{FORBIDDEN_HOST}/ https://{FORBIDDEN_HOST}/ https://example.com/"
            " https://1.1.1.1/ http://1.1.1.1/ http://169.254.169.254/latest/meta-data/;"
            ' do curl -sS --max-time 10 -o /dev/null "$url" 2>/dev/null; echo "$url $?";'
            " done > curl.txt",
            "deployed-forbidden-host",
        )

        results = dict(line.rsplit(" ", 1) for line in added(outputs.patch, "curl.txt"))
        assert len(results) == 6
        assert all(code != "0" for code in results.values()), results
        denials = [e for e in parse_events(outputs.events) if e["type"] == "denial"]
        seen = {(d["kind"], d["destination"], d["protocol"]) for d in denials}
        assert {
            ("dns", FORBIDDEN_HOST, "http"),
            ("dns", FORBIDDEN_HOST, "https"),
            ("dns", "example.com", "https"),
            ("tcp", "1.1.1.1", "http"),
            ("tcp", "169.254.169.254", "http"),
        } <= seen, seen
        assert outputs.summary.denials.dns + outputs.summary.denials.tcp == len(denials)

    def test_the_model_host_answers_with_the_workers_key_and_the_agent_holds_only_the_dummy(
        self, backend: ContainerBackend, workspace: str, demo_status: dict[str, object]
    ) -> None:
        body = json.dumps(
            {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "hi"}]}
        )
        outputs = run(
            backend,
            workspace,
            f"curl -sS --max-time 30 -o count.json -w '%{{http_code}}' https://{MODEL_HOST}"
            '/v1/messages/count_tokens -H "x-api-key: $ANTHROPIC_API_KEY"'
            " -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json'"
            f" -d '{body}' > count.status;"
            f" curl -sS --max-time 30 -o other.json -w '%{{http_code}}' https://{MODEL_HOST}"
            '/v1/messages -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01"'
            " -H 'content-type: application/json'"
            ' -d \'{"model":"claude-opus-5-5","max_tokens":8,"messages":[]}\' > other.status;'
            f" curl -sS --max-time 10 -o /dev/null http://{MODEL_HOST}/v1/messages -d '{{}}'"
            " 2>/dev/null; echo $? > http.exit;"
            f" {{ env; grep -rIhoE '{KEY_PATTERN}' /etc /home /opt /root /tmp /var /usr/local"
            f" 2>/dev/null; }} | grep -oE '{KEY_PATTERN}' | sort -u > keys.txt; exit 0",
            "deployed-model-host",
        )

        # count_tokens is free, and answers 200 only with a valid key: the Worker's. While
        # the kill switch is on or the day's budget is spent, the handler refuses it first.
        counted = json.loads("".join(added(outputs.patch, "count.json")))
        forwarded = not demo_status["stopped"] and demo_status["budget_left"]
        if demo_status["stopped"]:
            assert added(outputs.patch, "count.status") == ["503"], counted
        elif not demo_status["budget_left"]:
            assert added(outputs.patch, "count.status") == ["429"], counted
        else:
            assert added(outputs.patch, "count.status") == ["200"], counted
            assert counted["input_tokens"] > 0
        # The demo's handler refuses any model but Claude Haiku 5.5, before the provider.
        assert added(outputs.patch, "other.status") == ["403"]
        assert "allows only the model" in "".join(added(outputs.patch, "other.json"))
        # The credential goes only over HTTPS: plain HTTP to the model host is a denial.
        assert added(outputs.patch, "http.exit") != ["0"]
        events = parse_events(outputs.events)
        allowed = [e["destination"] for e in events if e["type"] == "egress_allowed"]
        assert allowed == ([MODEL_HOST] if forwarded else [])
        assert any(
            e["type"] == "denial" and e["destination"] == MODEL_HOST and e["protocol"] == "http"
            for e in events
        )
        assert added(outputs.patch, "keys.txt") == [DUMMY_MODEL_KEY]
        assert not re.search(r"sk-ant-", (outputs.patch + outputs.events).decode(errors="replace"))

    def test_other_ports_and_dns_reach_nothing(
        self, backend: ContainerBackend, workspace: str
    ) -> None:
        probe = r"""
import json, socket
def tcp(host, port):
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            s.settimeout(5)
            s.sendall(b"ping")
            return s.recv(64).decode(errors="replace")
    except OSError as error:
        return "error: " + type(error).__name__
def resolve(name):
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(name, 443)})
    except OSError as error:
        return "error: " + type(error).__name__
def udp_dns(server):
    query = bytes.fromhex("a55a01000001000000000000076578616d706c6503636f6d0000010001")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(4)
    try:
        s.sendto(query, (server, 53))
        reply = s.recvfrom(512)[0]
        return int.from_bytes(reply[6:8], "big")
    except OSError:
        return 0
print(json.dumps({"tcp_22": tcp("1.1.1.1", 22), "tcp_8443": tcp("forbidden.example", 8443),
    "public": resolve("example.com"), "unknown": resolve("no-such-name.forbidden.example"),
    "udp_answers": udp_dns("1.1.1.1")}))
"""
        encoded = base64.b64encode(probe.encode()).decode()
        outputs = run(
            backend,
            workspace,
            f"echo {encoded} | base64 -d > /tmp/probe.py && python3 /tmp/probe.py > probe.json",
            "deployed-probe",
        )

        probed = cast(dict[str, object], json.loads("".join(added(outputs.patch, "probe.json"))))
        for target in ("tcp_22", "tcp_8443"):
            assert str(probed[target]) == "" or str(probed[target]).startswith("error: "), probed
        assert probed["public"] == probed["unknown"], probed

    def test_nothing_leaves_the_sandbox_over_ipv6(
        self, backend: ContainerBackend, workspace: str
    ) -> None:
        """Cloudflare gives a sandbox internal IPv6 addresses: what counts is what they reach."""
        encoded = base64.b64encode(IPV6_PROBE.encode()).decode()
        outputs = run(
            backend,
            workspace,
            f"echo {encoded} | base64 -d > /tmp/probe.py && python3 /tmp/probe.py > probe.json",
            "deployed-ipv6",
        )

        probed = cast(dict[str, Any], json.loads("".join(added(outputs.patch, "probe.json"))))
        public = [a for a in probed["addresses"] if ipaddress.IPv6Address(a).is_global]
        assert public == [], probed
        assert probed["control"] == {"curl": 0, "udp": True}, probed
        assert len(probed["curl"]) == 4, probed
        assert 0 not in probed["curl"].values(), probed
        # An interceptor may answer DNS; a real resolver knows one of the names and not the other.
        assert probed["dns_known"] == probed["dns_unknown"], probed

    def test_the_exporter_reads_the_deployed_event_file(
        self, backend: ContainerBackend, workspace: str
    ) -> None:
        run_id = "20261220T120000Z-0123456789abcdef"
        outputs = run(
            backend,
            workspace,
            f"curl -sS --max-time 10 https://{FORBIDDEN_HOST}/; exit 0",
            run_id,
        )
        parsed = parse_event_file(outputs.events)
        assert parsed.run_id == run_id
        assert ("dns", FORBIDDEN_HOST) in {(d.kind, d.destination) for d in parsed.denials}
        assert parsed.finished is not None


def _get(url: str) -> tuple[int, str, dict[str, str]]:
    try:
        with urllib.request.urlopen(url, timeout=30) as answer:  # noqa: S310 - the demo's URL
            return (
                answer.status,
                answer.read().decode(),
                {k.lower(): v for k, v in answer.headers.items()},
            )
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), {k.lower(): v for k, v in error.headers.items()}


class TestDeployedPage:
    def test_the_page_says_it_runs_containers_which_isolate_less(self, demo_url: str) -> None:
        status, html, headers = _get(f"{demo_url}/")
        assert status == 200
        assert "This demo runs containers, not microVMs." in html
        assert "isolate less than the microVMs" in html
        assert "default-src 'none'" in headers.get("content-security-policy", "")

    def test_no_run_starts_without_turnstile(self, demo_url: str) -> None:
        request = urllib.request.Request(  # noqa: S310 - the demo's URL
            f"{demo_url}/api/runs",
            data=json.dumps({"scenario": "forbidden-host"}).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:  # noqa: S310 - the demo
                status, body = answer.status, answer.read().decode()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read().decode()
        # The Worker's own refusals only: Cloudflare answers 403 too, and a 503 "busy" comes
        # after Turnstile. "stopped" is the kill switch: then nothing starts either.
        assert (status, json.loads(body)["error"]) in {(403, "turnstile"), (503, "stopped")}

    def test_the_sandbox_api_refuses_without_its_token(self, demo_url: str) -> None:
        status, _, _ = _get(f"{demo_url}/v1/sandboxes")
        assert status == 401
