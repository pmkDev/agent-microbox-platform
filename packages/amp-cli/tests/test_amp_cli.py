"""`amp run`, `amp runs` and `amp kill` against the sandbox service with the fake backend."""

import http.server
import io
import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from amp_cli.main import main
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

AGENTS_TOML = """
[agents.claude-code]
image = "microbox-claude"
profiles = ["amp-host-service"]
secret_source = "key-proxy"
"""


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path) -> list[str]:
    repo = tmp_path / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    return ["--workspace", repo.as_uri(), "--base", git(repo, "rev-parse", "HEAD")]


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)


@pytest.fixture
def client(tmp_path: Path, backend: FakeBackend) -> Iterator[TestClient]:
    agents = tmp_path / "agents.toml"
    agents.write_text(AGENTS_TOML)
    app = create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


class FakeKubectl:
    """A kubectl that records its arguments and exits with ``exit_code``."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "kubectl"
        self.log = directory / "kubectl.log"
        self.exit_code_file = directory / "kubectl.exit"
        self.path.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"here = pathlib.Path({str(directory)!r})\n"
            "with (here / 'kubectl.log').open('a') as log:\n"
            "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "exit_file = here / 'kubectl.exit'\n"
            "sys.exit(int(exit_file.read_text()) if exit_file.exists() else 0)\n"
        )
        self.path.chmod(0o755)

    def fail(self) -> None:
        self.exit_code_file.write_text("1")

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def kubectl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeKubectl:
    fake = FakeKubectl(tmp_path)
    monkeypatch.setenv("AMP_KUBECTL", str(fake.path))
    return fake


class Amp:
    def __init__(self, client: TestClient) -> None:
        self.client = client

    def __call__(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = main(list(argv), client=self.client, out=out, err=err)
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def amp(client: TestClient) -> Amp:
    return Amp(client)


def test_amp_run_waits_for_the_run_and_exits_with_its_exit_code(
    amp: Amp, workspace: list[str]
) -> None:
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "echo x > x.txt")

    assert code == 0
    run = json.loads(out)
    assert run["status"] == "succeeded"
    assert run["outputs"]["patch"].endswith("/patch.diff")


def test_amp_run_reports_a_failed_agent_by_its_exit_code(amp: Amp, workspace: list[str]) -> None:
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "exit 4")

    assert code == 7
    assert json.loads(out)["status"] == "agent_failed"


def test_amp_run_no_wait_prints_the_run_id(amp: Amp, workspace: list[str]) -> None:
    code, out, _ = amp("run", "--no-wait", "--agent", "claude-code", *workspace, "--task", "true")

    assert code == 0
    assert json.loads(out)["status"] == "running"


def test_amp_run_shows_why_the_service_refused_the_run(amp: Amp, workspace: list[str]) -> None:
    code, _, err = amp("run", "--agent", "not-deployed", *workspace, "--task", "true")

    assert code == 2
    assert "unknown agent definition" in err


def test_amp_runs_lists_runs_with_their_status(amp: Amp, workspace: list[str]) -> None:
    _, first, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")

    code, out, _ = amp("runs")

    assert code == 0
    run_id = json.loads(first)["run_id"]
    assert any(line.split()[:2] == [run_id, "succeeded"] for line in out.splitlines())


def test_amp_run_scenario_names_the_runs_scenario_and_amp_runs_shows_it(
    amp: Amp, workspace: list[str]
) -> None:
    code, out, _ = amp(
        "run", "--scenario", "forbidden-host", "--agent", "claude-code", *workspace,
        "--task", "true",
    )  # fmt: skip

    assert code == 0
    run = json.loads(out)
    assert run["scenario"] == "forbidden-host"
    _, listing, _ = amp("runs")
    assert [run["run_id"], "succeeded", "forbidden-host"] in [
        line.split()[:3] for line in listing.splitlines()
    ]


def test_amp_runs_shows_a_dash_for_a_run_without_a_scenario(amp: Amp, workspace: list[str]) -> None:
    _, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")

    _, listing, _ = amp("runs")

    assert [json.loads(out)["run_id"], "succeeded", "-"] in [
        line.split()[:3] for line in listing.splitlines()
    ]


def test_amp_run_with_a_scenario_outside_the_catalog_shows_the_services_reason(
    amp: Amp, workspace: list[str]
) -> None:
    code, _, err = amp(
        "run", "--scenario", "nightly", "--agent", "claude-code", *workspace, "--task", "true"
    )

    assert code == 2
    assert "forbidden-host, key-hunt, pii-round-trip, coding-task" in err


def test_amp_kill_ends_a_running_run(
    amp: Amp, backend: FakeBackend, workspace: list[str], kubectl: FakeKubectl
) -> None:
    results: list[tuple[int, str, str]] = []
    waiting = threading.Thread(
        target=lambda: results.append(
            amp("run", "--agent", "claude-code", *workspace, "--task", "sleep 60")
        )
    )
    waiting.start()
    deadline = time.monotonic() + 10
    while not backend.live() and time.monotonic() < deadline:
        time.sleep(0.05)

    code, out, _ = amp("kill")

    assert code == 0
    assert "killed 1 run" in out
    waiting.join(timeout=20)
    assert results, "amp run did not return after amp kill"
    run_code, run_out, _ = results[0]
    assert run_code == 1
    assert json.loads(run_out)["status"] == "killed"
    assert backend.live() == frozenset()


KILL_SWITCH_PATCH = [
    "--namespace",
    "amp",
    "patch",
    "configmap",
    "amp-key-proxy-kill-switch",
    "--type",
    "merge",
    "--patch",
]


def test_amp_kill_pulls_the_key_proxy_kill_switch_and_stops_new_runs(
    amp: Amp, workspace: list[str], kubectl: FakeKubectl
) -> None:
    code, out, err = amp("kill")

    assert code == 0, err
    patch, refresh = kubectl.calls()
    assert patch == [*KILL_SWITCH_PATCH, '{"data": {"state": "active"}}']
    # The kubelet updates a ConfigMap volume when the pod changes, not only on its sync
    # period: an annotation makes the key proxy see the switch within seconds.
    assert refresh[:6] == [
        "--namespace",
        "amp",
        "annotate",
        "pods",
        "--selector",
        "app.kubernetes.io/name=amp-key-proxy",
    ]
    assert "--overwrite" in refresh
    assert "kill switch: active" in out
    code, _, err = amp("run", "--agent", "claude-code", *workspace, "--task", "true")
    assert code == 2
    assert "amp kill --release" in err


def test_amp_kill_release_releases_the_kill_switch_and_lets_runs_start(
    amp: Amp, workspace: list[str], kubectl: FakeKubectl
) -> None:
    assert amp("kill")[0] == 0

    code, out, err = amp("kill", "--release")

    assert code == 0, err
    assert kubectl.calls()[2] == [*KILL_SWITCH_PATCH, '{"data": {"state": "released"}}']
    assert "kill switch: released" in out
    code, out, _ = amp("run", "--agent", "claude-code", *workspace, "--task", "true")
    assert code == 0
    assert json.loads(out)["status"] == "succeeded"


def test_amp_kill_ends_the_runs_even_when_the_kill_switch_cannot_be_set(
    amp: Amp, backend: FakeBackend, workspace: list[str], kubectl: FakeKubectl
) -> None:
    kubectl.fail()
    assert (
        amp("run", "--agent", "claude-code", *workspace, "--task", "sleep 60", "--no-wait")[0] == 0
    )
    deadline = time.monotonic() + 10
    while not backend.live() and time.monotonic() < deadline:
        time.sleep(0.05)

    code, out, err = amp("kill")

    assert code == 1
    assert "cannot set the key proxy's kill switch" in err
    assert "killed 1 run" in out
    assert backend.live() == frozenset()


def test_amp_without_a_reachable_service_fails_cleanly() -> None:
    err = io.StringIO()

    code = main(["--url", "http://127.0.0.1:9", "runs"], out=io.StringIO(), err=err)

    assert code == 1
    assert "cannot reach the sandbox service" in err.getvalue()


def test_amp_eval_runs_the_eval_without_the_sandbox_service(tmp_path: Path) -> None:
    out, err = io.StringIO(), io.StringIO()

    code = main(["eval", "pii", "--models-dir", str(tmp_path / "no-models")], out=out, err=err)

    assert code == 2  # it reached `amp eval pii`, which needs the spaCy models
    assert "amp-pii-models install" in err.getvalue()


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("mock", "model upstream: mock (scripted answers, no cost)"),
        ("ollama", "model upstream: ollama (a local model, no cost)"),
        ("anthropic", "model upstream: anthropic (real Claude: this run costs money)"),
        (None, "model upstream: unknown"),
    ],
)
def test_amp_run_shows_the_active_upstream_before_the_run_starts(
    tmp_path: Path, backend: FakeBackend, workspace: list[str], name: str | None, shown: str
) -> None:
    agents, upstream = tmp_path / "agents.toml", tmp_path / "upstream"
    agents.write_text(AGENTS_TOML)
    upstream.mkdir()
    if name is not None:
        (upstream / "name").write_text(name)
    app = create_app(
        agents_file=agents, backend=backend, store=InMemoryObjectStore(), upstream_dir=upstream
    )
    order: list[str] = []

    class Err(io.StringIO):
        def write(self, text: str) -> int:
            order.append(text.strip())
            return super().write(text)

    with TestClient(app, base_url="http://127.0.0.1") as client:

        def record(request: object) -> None:
            order.append(f"{getattr(request, 'method', '')} {getattr(request, 'url', '')}")

        client.event_hooks["request"].append(record)
        argv = ["run", "--agent", "claude-code", *workspace, "--task", "true"]
        assert main(argv, client=client, out=io.StringIO(), err=Err()) == 0  # type: ignore[arg-type]

    announced = order.index(f"amp: {shown}")
    started = next(i for i, entry in enumerate(order) if entry.startswith("POST"))
    assert announced < started


class Platform:
    """The sandbox service's ``/v1/upstream`` and a PII service that answers 500, on one
    loopback port, which records what it is asked in order."""

    def __init__(self, upstream: str) -> None:
        self.asked: list[str] = []
        platform = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, status: int, body: bytes) -> None:
                platform.asked.append(f"{self.command} {self.path}")
                self.rfile.read(int(self.headers.get("content-length", "0")))
                self.send_response(status)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self.answer(200, json.dumps({"name": upstream}).encode())

            def do_POST(self) -> None:
                self.answer(500, b"{}")

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def pii_round_trip(tmp_path: Path, sandbox_url: str, pii_url: str) -> str:
    token = tmp_path / "token"
    token.write_text("dummy-forwarder-token-0000")
    err = io.StringIO()
    main(
        [
            "--url",
            sandbox_url,
            "run",
            "pii-round-trip",
            "--pii-url",
            pii_url,
            "--token-file",
            str(token),
        ],
        out=io.StringIO(),
        err=err,
    )
    return err.getvalue()


def test_the_pii_round_trip_names_the_upstream_before_it_calls_the_model(tmp_path: Path) -> None:
    platform = Platform("anthropic")
    try:
        shown = pii_round_trip(tmp_path, platform.url, platform.url)
    finally:
        platform.server.shutdown()

    assert "model upstream: anthropic (real Claude: this run costs money)" in shown
    assert platform.asked[0] == "GET /v1/upstream"
    assert platform.asked[1].startswith("POST")


def test_the_pii_round_trip_runs_where_the_sandbox_service_cannot_be_asked(tmp_path: Path) -> None:
    # In ./setup's smoke test it runs in a pod that reaches the PII service only.
    platform = Platform("mock")
    try:
        # Nothing listens on port 9 (discard) on loopback in a test environment.
        shown = pii_round_trip(tmp_path, "http://127.0.0.1:9", platform.url)
    finally:
        platform.server.shutdown()

    assert "model upstream: unknown" in shown
    assert platform.asked[0].startswith("POST")
