"""T2: the container backend under local ``wrangler dev`` (needs Docker).

Not collected by the T1 run (its name does not match ``test_*.py``); invoke it by path:

    (cd workers/sandbox && npm ci)
    uv run --locked pytest packages/amp-sandbox/tests/t2_container_backend.py

Without Docker, Node, the Worker's packages or lite mode's host firewall
(``deploy/lite-firewall.sh install``) every test here fails; nothing is skipped.

Two suites run against one Worker:

- ``TestContainerBackend``: the SandboxBackend contract suite (seam 2), unchanged, and the
  refusal of a repository with a repository config, which lite mode cannot honour.
- ``TestEgress``: lite mode's deny-by-default egress (spec user stories 47 and 48, the
  regression of cloudflare/sandbox-sdk#844). Each blocked case has a positive control: the
  same target answers a plain Docker container on this host (on a network of its own, which
  the firewall does not cover), so a block is the backend's doing, not a host that was
  never reachable.

The model upstream is a stub in the PII service's place: the Worker's model handler plays
a run's forwarder (ADR-0014), so the stub records the Worker's token and the run id it
receives. The PII service and key proxy behind it are proven in ``t2-setup``
(``.github/t2/check-lite-model-path.sh``).
"""

import base64
import ipaddress
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Generator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar, cast

import pytest
from _pytest.capture import CaptureManager
from amp_exporter.events import parse_event_file, parse_run_summary
from amp_sandbox.backend import (
    DUMMY_MODEL_KEY,
    BackendError,
    PiiCounts,
    RunOutputs,
    RunRefusedError,
    RunRequest,
    RunStatus,
    SandboxBackend,
)
from amp_sandbox.container import ContainerBackend
from amp_sandbox.repository_config import EXAMPLE
from amp_sandbox.run import execute_run, open_sandbox
from amp_sandbox.testing.contract import (
    AGENT,
    FORBIDDEN_HOST,
    PLANTED_CREDENTIAL,
    BackendConfig,
    BackendContract,
    MakeBackend,
    Workspace,
    configured_repository,
    git,
    parse_events,
)
from amp_sandbox.testing.worker import (
    SIDECAR_GUARD,
    WORKER_DIR,
    WorkerUnavailableError,
    local_worker,
)

API_TOKEN = "dummy-worker-token-0000"  # noqa: S105 - a dummy
#: The egress sidecar's control port (deploy/lite-firewall.sh, AMP_LITE_FW_SIDECAR_PORT).
SIDECAR_CONTROL_PORT = 39001
MODEL_HOST = "api.anthropic.com"
GUARD_LOG = SIDECAR_GUARD.with_name("lite-guard-log.sh")
#: The agent image the Worker maps to its sandbox image (wrangler.jsonc, AGENT_IMAGES).
SANDBOX_IMAGE_DOCKERFILE = WORKER_DIR / "container" / "Dockerfile"


@dataclass
class Upstream:
    """The model upstream the Worker's model handler forwards to (the PII service's place):
    records what it gets."""

    url: str
    requests: list[dict[str, str]] = field(default_factory=lambda: [])


class _UpstreamHandler(BaseHTTPRequestHandler):
    upstream: ClassVar[Upstream]

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        self.upstream.requests.append(
            {k.lower(): v for k, v in self.headers.items()} | {"path": self.path}
        )
        body = json.dumps(
            {
                "id": "msg_t2",
                "type": "message",
                "role": "assistant",
                "model": "mock",
                "content": [{"type": "text", "text": "upstream reached"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 2},
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        # As the PII service answers a forwarder: its detection count, run metadata.
        self.send_header("x-amp-pii-detections", "2")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="session")
def upstream() -> Generator[Upstream]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    _UpstreamHandler.upstream = Upstream(url=f"http://127.0.0.1:{server.server_address[1]}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield _UpstreamHandler.upstream
    server.shutdown()


@pytest.fixture(scope="session")
def worker_url(
    upstream: Upstream, tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> Generator[str]:
    state_dir = tmp_path_factory.mktemp("wrangler")
    try:
        with local_worker(
            api_token=API_TOKEN,
            pii_service_token=PLANTED_CREDENTIAL,
            model_upstream=upstream.url,
            state_dir=state_dir,
        ) as url:
            yield url
            if request.session.testsfailed:
                _show_guard_log(state_dir / "wrangler-dev.log", request.config)
    except WorkerUnavailableError as error:
        pytest.fail(f"T2 cannot run: {error}")


def _show_guard_log(log: Path, config: pytest.Config) -> None:
    """Which sidecars the guard sealed, and why not the others, in the job's log: a refused
    sandbox does not say it, and this output belongs to no failed test."""
    capture = config.pluginmanager.getplugin("capturemanager")
    assert isinstance(capture, CaptureManager)
    with capture.global_and_fixture_disabled():
        subprocess.run([str(GUARD_LOG), str(log)], check=False)  # noqa: S603 - our own script


def backend_for(worker_url: str, wall_clock_limit_s: float) -> ContainerBackend:
    return ContainerBackend(
        worker_url=worker_url, api_token=API_TOKEN, wall_clock_limit_s=wall_clock_limit_s
    )


class TestContainerBackend(BackendContract):
    run_limit_s = 60.0
    begun_after_s = 15.0

    @pytest.fixture
    def make_backend(self, worker_url: str) -> MakeBackend:
        def make(config: BackendConfig) -> ContainerBackend:
            # The Worker holds the credential, its token for the PII service (started with
            # it); this backend never does.
            assert config.model_credential == PLANTED_CREDENTIAL
            return backend_for(worker_url, config.wall_clock_limit_s)

        return make

    def test_a_repository_with_a_config_is_refused_and_leaves_no_sandbox(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        commit = configured_repository(tmp_path / "repo", EXAMPLE)

        with pytest.raises(RunRefusedError, match=r"lite mode offers no toolchains") as refused:
            self.hand_over(backend, tmp_path / "repo", commit, "true")

        assert refused.value.status is RunStatus.POLICY_REJECTED
        assert backend.live() == frozenset()

    def test_a_stopped_run_keeps_the_denials_it_had(
        self, backend: SandboxBackend, workspace: Workspace
    ) -> None:
        request = self.request(
            workspace, f"curl -s --max-time 10 https://{FORBIDDEN_HOST}/; sleep 600"
        )
        threading.Timer(10, request.stopped.set).start()

        outputs = execute_run(backend, request)

        assert "stopped" in (outputs.summary.error or "")
        assert outputs.summary.denials.dns == 1
        denials = [e for e in parse_events(outputs.events) if e["type"] == "denial"]
        assert [e["destination"] for e in denials] == [FORBIDDEN_HOST]


# --- Egress -------------------------------------------------------------------------------


def docker(*args: str, timeout: float = 600, check: bool = True) -> str:
    done = subprocess.run(  # noqa: S603 - fixed docker arguments of this test
        ["docker", *args],  # noqa: S607 - docker from PATH, as wrangler dev uses it
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )
    return done.stdout


def docker_gateway() -> str:
    """The address of this host on Docker's default bridge, where plain containers reach it."""
    return docker(
        "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"
    ).strip()


class _Echo(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.sendall(b"echo:" + self.request.recv(64))


class _DnsStub(socketserver.BaseRequestHandler):
    """Answers every A query with 192.0.2.53 (TEST-NET-1): a resolver the host controls."""

    def handle(self) -> None:
        query, sock = self.request
        if len(query) < 12:
            return
        answer = (
            query[:2]
            + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00"
            + query[12:]
            + b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\xc0\x00\x02\x35"
        )
        sock.sendto(answer, self.client_address)


@dataclass(frozen=True)
class HostServices:
    """Services on this host, on all interfaces: an HTTP server, a TCP echo, a DNS stub."""

    gateway: str
    http_port: int
    echo_port: int
    dns_port: int


#: Fixed ports for this machine's own test services, below the kernel's local port range:
#: lite mode's firewall closes that range (where Docker publishes) to everything but
#: loopback and the bridge, so an ephemeral port would block the positive controls too.
HOST_HTTP_PORT, HOST_ECHO_PORT, HOST_DNS_PORT, CONTROL_PORT, CONTROL_PORT_V6 = (
    18791,
    18792,
    18793,
    18798,
    18799,
)


@pytest.fixture(scope="module")
def host_services() -> Generator[HostServices]:
    http = ThreadingHTTPServer(("0.0.0.0", HOST_HTTP_PORT), _UpstreamHandler)  # noqa: S104 - reached from containers
    echo = socketserver.ThreadingTCPServer(("0.0.0.0", HOST_ECHO_PORT), _Echo)  # noqa: S104
    dns = socketserver.ThreadingUDPServer(("0.0.0.0", HOST_DNS_PORT), _DnsStub)  # noqa: S104
    for server in (http, echo, dns):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield HostServices(
        gateway=docker_gateway(),
        http_port=int(http.server_address[1]),
        echo_port=int(echo.server_address[1]),
        dns_port=int(dns.server_address[1]),
    )
    for server in (http, echo, dns):
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def sandbox_image() -> str:
    """The sandbox image, built for the positive controls from the Worker's own Dockerfile."""
    tag = "amp-t2-sandbox-control:latest"
    docker("build", "--quiet", "--tag", tag, str(SANDBOX_IMAGE_DOCKERFILE.parent))
    return tag


# The probe runs in the sandbox and, as the positive control, in a plain container on the
# same Docker host. It prints one JSON object.
PROBE = r"""
import json, socket, subprocess, sys
gateway = sys.argv[1]
http_port, echo_port, dns_port = (int(arg) for arg in sys.argv[2:5])

def curl(url):
    argv = ["curl", "-sS", "--max-time", "8", "-o", "/dev/null", "-w", "%{http_code}", url]
    done = subprocess.run(argv, capture_output=True, text=True)
    return {"exit": done.returncode, "status": done.stdout}

def tcp_echo(host, port):
    try:
        with socket.create_connection((host, port), timeout=5) as s:
            s.settimeout(5)
            s.sendall(b"ping")
            return s.recv(64).decode(errors="replace")
    except OSError as error:
        return "error: " + type(error).__name__

def dns_query(server, port, name):
    labels = b"".join(bytes([len(p)]) + p.encode() for p in name.split("."))
    query = bytes.fromhex("a55a01000001000000000000") + labels + b"\x00\x00\x01\x00\x01"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(4)
    try:
        s.sendto(query, (server, port))
        reply = s.recvfrom(512)[0]
    except OSError as error:
        return {"answers": 0, "error": type(error).__name__}
    answers = int.from_bytes(reply[6:8], "big")
    return {"answers": answers, "rcode": reply[3] & 15, "tail": reply[-4:].hex()}

def ipv6_addresses():
    # /proc/net/if_inet6: address, index, prefix length, scope, flags, interface.
    try:
        lines = open("/proc/net/if_inet6").read().split("\n")
    except OSError:
        return []
    return [line.split()[0] + "%" + line.split()[5] for line in lines if line.strip()]

def resolve(name):
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(name, 443)})
    except OSError as error:
        return "error: " + type(error).__name__

print(json.dumps({
    "host_http": curl(f"http://{gateway}:{http_port}/"),
    "host_tcp_echo": tcp_echo(gateway, echo_port),
    "host_udp_dns": dns_query(gateway, dns_port, "answered-by-the-stub.example"),
    "public_tcp_22": tcp_echo("1.1.1.1", 22),
    "public_tcp_8443": tcp_echo("forbidden.example", 8443),
    "public_resolver": dns_query("1.1.1.1", 53, "example.com"),
    "resolved_public_name": resolve("example.com"),
    "resolved_unknown_name": resolve("no-such-name.forbidden.example"),
    "ipv6_addresses": ipv6_addresses(),
}))
"""


def probe_args(services: HostServices) -> list[str]:
    return [
        services.gateway,
        str(services.http_port),
        str(services.echo_port),
        str(services.dns_port),
    ]


def make_workspace(root: Path) -> Workspace:
    repo = root / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("egress\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t2", "-c", "user.email=t2@example.invalid", "commit", "-qm", "base")
    return Workspace(repo.as_uri(), git(repo, "rev-parse", "HEAD").strip())


def run_task(
    backend: ContainerBackend, workspace: Workspace, task: str, run_id: str = "egress-run"
) -> RunOutputs:
    request = RunRequest(
        run_id=run_id,
        agent=AGENT,
        workspace_repository=workspace.repository,
        base_commit=workspace.base_commit,
        task=task,
    )
    return execute_run(backend, request)


@pytest.fixture(scope="module")
def control(host_services: HostServices, sandbox_image: str) -> Generator[dict[str, object]]:
    """The probe from a plain container: what each target answers when nothing blocks it.

    It runs on a network of its own: lite mode's host firewall covers Docker's default
    bridge, where wrangler dev puts every sandbox, and would block the control too.
    """
    network = "amp-t2-control"
    docker("network", "rm", network, check=False)
    docker("network", "create", network)
    try:
        answer = docker(
            "run", "--rm", "--network", network, sandbox_image,
            "python3", "-c", PROBE, *probe_args(host_services),
        )  # fmt: skip
        yield cast(dict[str, object], json.loads(answer))
    finally:
        docker("network", "rm", network, check=False)


@pytest.fixture(scope="module")
def probed(
    worker_url: str, host_services: HostServices, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, object]:
    """The probe from inside a sandbox, once for the class."""
    encoded = base64.b64encode(PROBE.encode()).decode()
    outputs = run_task(
        backend_for(worker_url, wall_clock_limit_s=120.0),
        make_workspace(tmp_path_factory.mktemp("probe")),
        f"echo {encoded} | base64 -d > /tmp/probe.py &&"
        f" python3 /tmp/probe.py {' '.join(probe_args(host_services))} > probe.json",
    )
    assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
    return cast(dict[str, object], json.loads("".join(_added(outputs.patch, "probe.json"))))


class TestEgress:
    @pytest.fixture
    def backend(self, worker_url: str) -> ContainerBackend:
        return backend_for(worker_url, wall_clock_limit_s=60.0)

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Workspace:
        return make_workspace(tmp_path)

    def run(self, backend: ContainerBackend, workspace: Workspace, task: str) -> RunOutputs:
        return run_task(backend, workspace, task)

    def test_a_forbidden_host_is_blocked_over_http_and_https(
        self, backend: ContainerBackend, workspace: Workspace, upstream: Upstream
    ) -> None:
        before = len(upstream.requests)
        outputs = self.run(
            backend,
            workspace,
            f"for url in http://{FORBIDDEN_HOST}/ https://{FORBIDDEN_HOST}/ https://example.com/"
            " https://1.1.1.1/ http://1.1.1.1/;"
            ' do curl -sS --max-time 10 -o /dev/null "$url" 2>/dev/null; echo "$url $?";'
            " done > curl.txt",
        )

        results = dict(line.rsplit(" ", 1) for line in _added(outputs.patch, "curl.txt"))
        assert len(results) == 5
        assert all(code != "0" for code in results.values()), results
        denials = [e for e in parse_events(outputs.events) if e["type"] == "denial"]
        seen = {(d["kind"], d["destination"], d["protocol"]) for d in denials}
        # HTTPS to an address carries no server name: blocked, but with no destination to
        # report (docs/limits.md). Everything else is a denial event.
        assert {
            ("dns", FORBIDDEN_HOST, "http"),
            ("dns", FORBIDDEN_HOST, "https"),
            ("dns", "example.com", "https"),
            ("tcp", "1.1.1.1", "http"),
        } <= seen, seen
        assert outputs.summary.denials.dns + outputs.summary.denials.tcp == len(denials)
        assert len(upstream.requests) == before, "a forbidden request reached the model upstream"

    def test_the_allowed_host_reaches_the_pii_service_with_the_workers_token_and_the_run_id(
        self, backend: ContainerBackend, workspace: Workspace, upstream: Upstream
    ) -> None:
        before = len(upstream.requests)
        outputs = self.run(
            backend,
            workspace,
            f"curl -sS --max-time 20 -D model.headers https://{MODEL_HOST}/v1/messages"
            ' -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01"'
            " -H 'content-type: application/json'"
            ' -d \'{"model":"mock","max_tokens":8,"messages":[{"role":"user","content":"hi"}]}\''
            " > model.json; echo $? > model.exit;"
            f" curl -sS --max-time 10 -o /dev/null http://{MODEL_HOST}/v1/messages"
            " -d '{}' 2>/dev/null; echo $? > model-http.exit",
        )

        assert outputs.summary.status is RunStatus.SUCCEEDED
        assert _added(outputs.patch, "model.exit") == ["0"]
        reply = json.loads("".join(_added(outputs.patch, "model.json")))
        assert reply["content"][0]["text"] == "upstream reached"
        received = upstream.requests[before:]
        assert [r["path"] for r in received] == ["/v1/messages"], "plain HTTP reached the upstream"
        # The forwarder's role: the Worker's own token and the run, no model credential.
        assert received[0]["authorization"] == f"Bearer {PLANTED_CREDENTIAL}"
        assert received[0]["x-run-id"] == "egress-run"
        assert "x-api-key" not in received[0]
        assert DUMMY_MODEL_KEY not in json.dumps(received)
        events = parse_events(outputs.events)
        assert [e["destination"] for e in events if e["type"] == "egress_allowed"] == [MODEL_HOST]
        # The credential goes only over HTTPS: plain HTTP to the model host is a denial.
        assert _added(outputs.patch, "model-http.exit") != ["0"]
        assert any(
            e["type"] == "denial" and e["destination"] == MODEL_HOST and e["protocol"] == "http"
            for e in events
        )
        assert PLANTED_CREDENTIAL.encode() not in outputs.patch + outputs.events
        # The PII service's detection count is the run's, never the sandbox's.
        answer_headers = "\n".join(_added(outputs.patch, "model.headers")).lower()
        assert "content-type: application/json" in answer_headers
        assert "x-amp-pii-detections" not in answer_headers
        assert outputs.pii == PiiCounts(model_requests=1, detections=2)

    def test_the_exporter_reads_the_event_file_and_summary(
        self, backend: ContainerBackend, workspace: Workspace
    ) -> None:
        run_id = "20261219T120000Z-0123456789abcdef"  # agent-microbox's format, as the service's
        outputs = run_task(
            backend,
            workspace,
            f"curl -sS --max-time 10 https://{FORBIDDEN_HOST}/ http://1.1.1.1/; exit 0",
            run_id=run_id,
        )

        parsed = parse_event_file(outputs.events)
        assert parsed.run_id == run_id
        assert {(d.kind, d.destination) for d in parsed.denials} == {
            ("dns", FORBIDDEN_HOST),
            ("tcp", "1.1.1.1"),
        }
        assert parsed.finished is not None
        assert parsed.finished.status == "succeeded"
        summary = parse_run_summary(json.dumps(outputs.summary.to_json()).encode())
        assert (summary.status, summary.exit_code) == ("succeeded", 0)

    def test_a_non_http_port_on_a_public_address_is_blocked(
        self, probed: dict[str, object]
    ) -> None:
        # Nothing comes back: no banner from 1.1.1.1:22, nothing from a name on port 8443.
        for target in ("public_tcp_22", "public_tcp_8443"):
            answer = str(probed[target])
            assert answer == "" or answer.startswith("error: "), probed

    def test_dns_answers_no_real_address(self, probed: dict[str, object]) -> None:
        # Every name resolves to the interceptor alone, a real one exactly like one that does
        # not exist, also when a public resolver is asked directly: the query never leaves.
        interceptor = probed["resolved_unknown_name"]
        assert probed["resolved_public_name"] == interceptor, probed
        public = cast(dict[str, object], probed["public_resolver"])
        assert public["answers"] == 0 or (
            isinstance(interceptor, list)
            and str(ipaddress.ip_address(bytes.fromhex(str(public["tail"])))) in interceptor
        ), probed

    def test_services_on_the_docker_host_are_not_reachable(
        self, probed: dict[str, object], control: dict[str, object]
    ) -> None:
        assert control["host_http"] == {"exit": 0, "status": "200"}, control
        assert control["host_tcp_echo"] == "echo:ping", control

        assert cast(dict[str, object], probed["host_http"])["exit"] != 0, probed
        assert not str(probed["host_tcp_echo"]).startswith("echo:"), probed

    def test_ipv6_is_off_in_the_sandbox(self, probed: dict[str, object]) -> None:
        # Lite mode's host firewall is IPv4 only; this is why that suffices. Loopback's ::1
        # may stay, it reaches nothing outside the sandbox.
        addresses = cast(list[str], probed["ipv6_addresses"])
        assert all(a.startswith("0" * 31 + "1%") for a in addresses), addresses

    def test_udp_does_not_leave_the_sandbox(
        self, probed: dict[str, object], control: dict[str, object]
    ) -> None:
        assert cast(dict[str, object], control["host_udp_dns"])["tail"] == "c0000235", control

        assert cast(dict[str, object], probed["host_udp_dns"])["answers"] == 0, probed


# --- The egress sidecar's control port ------------------------------------------------------


def _running(*, sidecars: bool) -> list[str]:
    names = docker(
        "ps", "--filter", "name=-amp-sandbox-RunSandbox-", "--format", "{{.ID}} {{.Names}}"
    ).splitlines()
    return [line.split()[0] for line in names if line.endswith("-proxy") == sidecars]


def _sidecars() -> list[str]:
    """Every egress sidecar wrangler dev started (it keeps them until it exits)."""
    return _running(sidecars=True)


def _agent_containers() -> list[str]:
    """Every sandbox's own container, without the sidecars."""
    return _running(sidecars=False)


def _published(container: str) -> list[tuple[str, str, int]]:
    """(container port, host address, host port) of everything the container publishes."""
    ports: list[tuple[str, str, int]] = []
    for line in docker("port", container).splitlines():
        inside, _, outside = line.partition(" -> ")
        address, _, port = outside.rpartition(":")
        ports.append((inside.strip(), address, int(port)))
    return ports


def _reach_from_another_network(
    image: str, targets: dict[str, str], *, ipv6: bool = False
) -> dict[str, str]:
    """GET each URL from a container on a network of its own: the HTTP status, or the error.

    ``GATEWAY`` in a URL is this machine's address on that network (IPv6 with ``ipv6``).
    Its traffic arrives on another interface than Docker's default bridge and than
    loopback, as a LAN neighbour's or a pod's does.
    """
    network = "amp-t2-sidecar-control6" if ipv6 else "amp-t2-sidecar-control"
    docker("network", "rm", network, check=False)
    docker("network", "create", *(["--ipv6"] if ipv6 else []), network)
    gateways = docker(
        "network", "inspect", network, "--format", "{{range .IPAM.Config}}{{.Gateway}} {{end}}"
    ).split()
    [gateway] = [g for g in gateways if (":" in g) == ipv6]
    gateway = f"[{gateway}]" if ipv6 else gateway
    script = (
        "import json, sys, urllib.request\n"
        "out = {}\n"
        "for name, url in json.loads(sys.argv[1]).items():\n"
        "    try:\n"
        "        out[name] = str(urllib.request.urlopen(url, timeout=5).status)\n"
        "    except Exception as error:\n"
        "        out[name] = 'error: ' + type(error).__name__\n"
        "print(json.dumps(out))\n"
    )
    resolved = {name: url.replace("GATEWAY", gateway) for name, url in targets.items()}
    try:
        answer = docker(
            "run", "--rm", "--network", network, image,
            "python3", "-c", script, json.dumps(resolved),
        )  # fmt: skip
    finally:
        docker("network", "rm", network, check=False)
    return cast(dict[str, str], json.loads(answer))


def test_the_sidecars_control_port_answers_this_machine_and_no_one_else(
    worker_url: str, sandbox_image: str, tmp_path: Path
) -> None:
    run_task(backend_for(worker_url, 60.0), make_workspace(tmp_path), "true", run_id="sidecar-run")
    sidecars = _sidecars()
    assert sidecars, "wrangler dev started no egress sidecar"
    published = [(sidecar, *port) for sidecar in sidecars for port in _published(sidecar)]
    # Exactly the control port: if the pinned workerd moves it, the firewall's rule no
    # longer covers it, and this fails. Docker publishes it on IPv4 and, with IPv6 on this
    # machine, on [::] through docker-proxy.
    assert {inside for _, inside, _, _ in published} == {f"{SIDECAR_CONTROL_PORT}/tcp"}, published
    addresses = {address for _, _, address, _ in published}
    assert addresses <= {"0.0.0.0", "[::]"}, published  # noqa: S104

    # A plain container on Docker's bridge with a published port: the positive control.
    control = docker(
        "run", "--detach", "--rm", "--publish", f"{CONTROL_PORT}:8000", sandbox_image,
        "python3", "-m", "http.server", "8000",
    ).strip()  # fmt: skip
    try:
        control_port = _published(control)[0][2]
        targets = {"control": f"http://GATEWAY:{control_port}/"}
        targets |= {f"sidecar-{port}": f"http://GATEWAY:{port}/ca" for _, _, _, port in published}
        deadline = time.monotonic() + 30
        while (reached := _reach_from_another_network(sandbox_image, targets))["control"] != "200":
            assert time.monotonic() < deadline, (reached, _firewall())
            time.sleep(1)
    finally:
        docker("rm", "--force", control, check=False)

    # This machine reaches every control port (workerd needs it: the CA, its egress setting).
    for _, _, _, port in published:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ca", timeout=5) as answer:
            assert answer.status == 200
            assert b"BEGIN CERTIFICATE" in answer.read()
    # Another network (a LAN neighbour, a pod) does not: no CA, no PUT /egress, no CONNECT
    # into the sandbox's network.
    sidecar_answers = {name: answer for name, answer in reached.items() if name != "control"}
    assert all(answer.startswith("error: ") for answer in sidecar_answers.values()), (
        reached,
        _firewall(),
    )
    if "[::]" in addresses:
        _the_control_port_is_closed_over_ipv6(sandbox_image, published)


class _IPv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _the_control_port_is_closed_over_ipv6(
    image: str, published: list[tuple[str, str, str, int]]
) -> None:
    """Over IPv6, docker-proxy relays to the sidecar from this machine: the IPv4 rule cannot
    see it, the IPv6 rule must (Docker's random ports, except over loopback)."""
    # The positive control: a service on this machine on a fixed port below Docker's range.
    server = _IPv6Server(("::", CONTROL_PORT_V6), _UpstreamHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        targets = {"control": f"http://GATEWAY:{CONTROL_PORT_V6}/"}
        targets |= {
            f"sidecar-{port}": f"http://GATEWAY:{port}/ca"
            for _, _, address, port in published
            if address == "[::]"
        }
        reached = _reach_from_another_network(image, targets, ipv6=True)
    finally:
        server.shutdown()
        server.server_close()
    assert reached["control"] == "200", (reached, _firewall())
    sidecar_answers = {name: answer for name, answer in reached.items() if name != "control"}
    assert all(answer.startswith("error: ") for answer in sidecar_answers.values()), (
        reached,
        _firewall(),
    )


# --- A sandbox behind its own sidecar only (ADR-0016) -----------------------------------------

#: The guard that seals each egress sidecar (deploy/lite-sidecar-guard.sh).
GUARD_PROCESS = "lite-sidecar-guard.sh"

# Run in a sandbox as the agent: `PUT /egress` and `GET /ca` at the sidecar's control port, at
# every address that reaches the shared network namespace, and the same at a listener of the
# agent's own (the positive control: the sandbox's loopback works). The setting it sends is the
# one the sandbox has anyway, so a sidecar that takes it changes nothing.
CONTROL_PORT_PROBE = r"""
import http.client, http.server, json, socket, sys, threading
port = int(sys.argv[1])

class Own(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()
    def do_PUT(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.do_GET()
    def log_message(self, *args):
        pass

def ask(address, port, method, path, body=None):
    connection = http.client.HTTPConnection(address, port, timeout=5)
    try:
        connection.request(method, path, body)
        return str(connection.getresponse().status)
    except OSError as error:
        return "error: " + type(error).__name__

own = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Own)
threading.Thread(target=own.serve_forever, daemon=True).start()
setting = json.dumps({"internet": {"enabled": False}})
bridge = socket.gethostbyname(socket.gethostname())
status = dict(line.split(":", 1) for line in open("/proc/self/status") if ":" in line)
out = {"bridge_address": bridge, "own": {}, "sidecar": {}, "sidecar_ipv6": {}}
out |= {name: int(status[name], 16) for name in ("CapEff", "CapBnd")}
requests = (("PUT", "/egress", setting), ("GET", "/ca", None))
for address in ("127.0.0.1", "127.9.9.9", "0.0.0.0", bridge):
    out["own"][address] = ask(address, own.server_address[1], "PUT", "/egress", setting)
    for method, path, body in requests:
        out["sidecar"][f"{method} {address}"] = ask(address, port, method, path, body)
for address in ("::1", "::ffff:127.0.0.1"):
    for method, path, body in requests:
        out["sidecar_ipv6"][f"{method} {address}"] = ask(address, port, method, path, body)
print(json.dumps(out))
"""

# Run in a sandbox or on this machine: one HTTP request for a host name through an egress
# port, spoken as the egress sidecar speaks it to workerd (HTTP CONNECT with X-Hostname).
EGRESS_PORT_PROBE = r"""
import json, socket, sys
gateway, port, host = sys.argv[1], int(sys.argv[2]), sys.argv[3]
try:
    with socket.create_connection((gateway, port), timeout=5) as s:
        s.settimeout(10)
        s.sendall(f"CONNECT 192.0.2.1:80 HTTP/1.1\r\nHost: 192.0.2.1:80\r\nX-Hostname: {host}\r\n\r\n".encode())
        accepted = s.recv(4096).decode(errors="replace").split("\r\n")[0]
        s.sendall(f"GET / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        answer = s.recv(4096).decode(errors="replace").split("\r\n")[0]
        print(json.dumps({"connect": accepted, "answer": answer}))
except OSError as error:
    print(json.dumps({"connect": "error: " + type(error).__name__}))
"""  # noqa: E501


def python_task(script: str, *args: str, output: str) -> str:
    """A shell task that runs a Python script and writes what it prints to ``output``."""
    encoded = base64.b64encode(script.encode()).decode()
    return (
        f"echo {encoded} | base64 -d > /tmp/probe.py &&"
        f" python3 /tmp/probe.py {' '.join(args)} > {output}"
    )


def _egress_port(sidecar: str) -> int:
    """The egress port workerd opened for this sidecar's sandbox (its own arguments say it)."""
    arguments = cast(
        list[str], json.loads(docker("inspect", sidecar, "--format", "{{json .Args}}"))
    )
    return int(arguments[arguments.index("--http-egress-port") + 1])


def _denied_hosts(outputs: RunOutputs) -> list[str]:
    return [str(e["destination"]) for e in parse_events(outputs.events) if e["type"] == "denial"]


def test_a_sandbox_cannot_reconfigure_its_egress_through_its_sidecars_control_port(
    worker_url: str, tmp_path: Path
) -> None:
    outputs = run_task(
        backend_for(worker_url, 60.0),
        make_workspace(tmp_path),
        python_task(CONTROL_PORT_PROBE, str(SIDECAR_CONTROL_PORT), output="control.json"),
        run_id="control-port-run",
    )

    assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
    probe = json.loads("".join(_added(outputs.patch, "control.json")))
    assert ipaddress.ip_address(probe["bridge_address"]) in ipaddress.ip_network(
        docker(
            "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Subnet}}"
        ).strip()
    ), probe
    assert set(probe["own"].values()) == {"204"}, probe
    assert len(probe["sidecar"]) == 8, probe
    assert set(probe["sidecar"].values()) == {"error: ConnectionRefusedError"}, probe
    # The agent has no capability, and nothing in its container can ever have NET_ADMIN (12),
    # which removing the rules takes.
    assert probe["CapEff"] == 0, probe
    assert not probe["CapBnd"] & 1 << 12, probe
    # With IPv6 on this machine the sidecar listens on ::1 too; without, there is no ::1.
    assert all(answer.startswith("error: ") for answer in probe["sidecar_ipv6"].values()), probe


def test_a_sandbox_cannot_reach_another_sandboxs_egress_port(
    worker_url: str, tmp_path: Path
) -> None:
    backend = backend_for(worker_url, 60.0)
    workspace = make_workspace(tmp_path)
    gateway = docker_gateway()
    before = set(_sidecars())
    with open_sandbox(
        backend,
        RunRequest(
            run_id="attacked-run",
            agent=AGENT,
            workspace_repository=workspace.repository,
            base_commit=workspace.base_commit,
            task="true",
        ),
    ) as attacked:
        [sidecar] = set(_sidecars()) - before
        port = _egress_port(sidecar)
        # The positive control: the port is open and serves whoever speaks to it as the other
        # sandbox, whose event file then holds the request.
        served = subprocess.run(  # noqa: S603 - this test's own script
            [sys.executable, "-c", EGRESS_PORT_PROBE, gateway, str(port), "this-machine.example"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(served.stdout)["connect"].startswith("HTTP/1.1 200"), served.stdout

        attacker = run_task(
            backend,
            workspace,
            python_task(
                EGRESS_PORT_PROBE,
                gateway,
                str(port),
                "another-sandbox.example",
                output="other.json",
            )
            + "; curl -sS --max-time 10 -o /dev/null http://own-handler.example/ 2>/dev/null"
            "; exit 0",
            run_id="attacking-run",
        )
        backend.exec(attacked)
        attacked_outputs = backend.collect(attacked)

    probe = json.loads("".join(_added(attacker.patch, "other.json")))
    assert probe == {"connect": "error: ConnectionRefusedError"}, probe
    assert _denied_hosts(attacked_outputs) == ["this-machine.example"]
    # The sandbox's own egress still works: its request reached its own handler.
    assert _denied_hosts(attacker) == ["own-handler.example"]


def test_no_agent_runs_in_a_sandbox_whose_sidecar_is_not_sealed(
    worker_url: str, tmp_path: Path
) -> None:
    """Fail closed: with the guard stopped, the start fails before the agent's first command."""
    guards = [
        int(pid)
        for pid in subprocess.run(  # noqa: S603 - fixed arguments
            ["pgrep", "--full", GUARD_PROCESS],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
    ]
    for pid in guards:
        os.kill(pid, signal.SIGSTOP)
    try:
        with pytest.raises(BackendError, match="control port"):
            run_task(backend_for(worker_url, 60.0), make_workspace(tmp_path), "true")
    finally:
        for pid in guards:
            os.kill(pid, signal.SIGCONT)
    assert guards, "no guard was running"


# --- No extra privileges under WSL2 -----------------------------------------------------------

# Loaded into wrangler's Node before anything else: the kernel release of WSL2, by which
# miniflare decides to give containers more privileges (issue 87). CI has no WSL2.
WSL2_KERNEL = """
const os = require("node:os");
const release = os.release();
os.release = () => release + "-microsoft-standard-WSL2";
"""


def _privileges_under_wsl2(tmp_path: Path, extra: dict[str, str]) -> dict[str, object]:
    """What Docker gave a sandbox's container under a wrangler dev that sees a WSL2 kernel."""
    kernel = tmp_path / "wsl2-kernel.cjs"
    kernel.write_text(WSL2_KERNEL)
    before = set(_agent_containers())
    with local_worker(
        api_token=API_TOKEN,
        pii_service_token=PLANTED_CREDENTIAL,
        model_upstream="http://127.0.0.1:9",
        state_dir=tmp_path / "wrangler",
        wrangler_environment={"NODE_OPTIONS": f"--require={kernel}", **extra},
    ) as url:
        workspace = make_workspace(tmp_path)
        request = RunRequest(
            run_id="wsl2-run",
            agent=AGENT,
            workspace_repository=workspace.repository,
            base_commit=workspace.base_commit,
            task="true",
        )
        with open_sandbox(backend_for(url, 60.0), request):
            [sandbox] = set(_agent_containers()) - before
            host_config = json.loads(docker("inspect", sandbox, "--format", "{{json .HostConfig}}"))
    return {name: host_config[name] for name in ("CapAdd", "Devices", "SecurityOpt", "Privileged")}


def test_a_sandbox_gets_no_extra_privileges_under_wsl2(tmp_path: Path) -> None:
    (tmp_path / "control").mkdir()
    (tmp_path / "guarded").mkdir()
    # The positive control: with plain docker the simulated kernel makes miniflare grant them.
    control = _privileges_under_wsl2(tmp_path / "control", {"WRANGLER_DOCKER_BIN": "docker"})
    assert control["CapAdd"] == ["SYS_ADMIN"], control
    assert [d["PathOnHost"] for d in cast(list[dict[str, str]], control["Devices"])] == [
        "/dev/fuse"
    ], control
    assert control["SecurityOpt"] == ["apparmor:unconfined"], control

    guarded = _privileges_under_wsl2(tmp_path / "guarded", {})
    assert not any(guarded.values()), guarded


def _firewall() -> str:
    """For a failure's message: the rules that decide, as far as this user may read them."""
    out: list[str] = []
    for command in (
        ["iptables", "-S"],
        ["iptables", "-t", "nat", "-S"],
        ["ip6tables", "-S", "INPUT"],
    ):
        done = subprocess.run(  # noqa: S603 - fixed diagnostic commands
            ["sudo", "-n", *command],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        out.append(f"$ {' '.join(command)}\n{done.stdout}{done.stderr}")
    out.append(docker("version", "--format", "{{.Server.Version}}", check=False))
    return "\n".join(out)


def _added(patch: bytes, path: str) -> list[str]:
    """The lines of a file the patch adds."""
    lines: list[str] = []
    inside = False
    for line in patch.decode(errors="replace").splitlines():
        if line.startswith("+++ "):
            inside = line == f"+++ b/{path}"
        elif inside and line.startswith("+"):
            lines.append(line[1:])
    return lines
