"""``deploy/upstream.sh`` switches the platform to real Claude and back (docs/real-claude.md),
with stand-ins for k3s and helm: what it says when something is missing, and that no
failure leaves the platform on anything but the mock model."""

import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from amp_cli.main import main
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deploy" / "upstream.sh"
#: The token refresher's log lines. Its own tests compare them with what the binary writes
#: (crates/token-refresher/tests/refresher.rs), so both sides hold the same format.
LOG_LINES = ROOT / "crates" / "token-refresher" / "tests" / "fixtures"

RULE = "fdrl_dummy0000"
ORGANIZATION = "00000000-0000-0000-0000-000000000000"
ACCOUNT = "svac_dummy0000"
SETUP = f"""\
ANTHROPIC_FEDERATION_RULE_ID={RULE}
ANTHROPIC_ORGANIZATION_ID={ORGANIZATION}
ANTHROPIC_SERVICE_ACCOUNT_ID={ACCOUNT}
ANTHROPIC_WORKSPACE_ID=
AMP_CLUSTER_KEY_ID=key-one
"""

#: k3s kubectl against a cluster kept in files: the upstream, the refresher's log, the
#: status the count_tokens probe gets (the probe's own code runs). It logs every call.
#: ``lingers`` is how many more times the pod with the token is still there after a switch
#: back; with ``stuck`` the key proxy's new pod never gets ready, and with ``hangs`` the
#: script is still waiting for it. ``configmap`` holds the files of the ConfigMap
#: amp-key-proxy-upstream, as the sandbox service's volume shows them.
K3S = """#!{python}
import io, json, os, pathlib, sys, time, urllib.error, urllib.request
cluster = pathlib.Path(os.environ["CLUSTER"])
arguments = sys.argv[2:]
line = " ".join(arguments)
with (cluster / "calls").open("a") as calls:
    calls.write(line + "\\n")
real = (cluster / "configmap" / "name").read_text() == "anthropic"
accepted = (cluster / "accepted").exists()
lingers = int((cluster / "lingers").read_text())
if "/readyz" in line:
    sys.exit(0 if (cluster / "up").exists() else 1)
elif "/openid/v1/jwks" in line:
    key = {{"use": "sig", "kty": "RSA", "kid": (cluster / "kid").read_text(), "n": "AQAB"}}
    print(json.dumps({{"keys": [key]}}, separators=(",", ":")))
elif "openid-configuration" in line:
    print('{{"issuer":"https://kubernetes.default.svc.cluster.local","jwks_uri":"https://x"}}')
elif "get configmap" in line and "amp-key-proxy-upstream" in line:
    if (cluster / "forbidden").exists():
        sys.exit("Error from server (Forbidden)")
    field = cluster / "configmap" / line.split("{{.data.")[1].split("}}")[0]
    print(field.read_text() if field.exists() else "", end="")
elif line.startswith("patch configmap") and "amp-key-proxy-upstream" in line:
    for key, value in json.loads(arguments[-1])["data"].items():
        if value is None:
            (cluster / "configmap" / key).unlink(missing_ok=True)
        else:
            (cluster / "configmap" / key).write_text(value)
elif "get pods" in line and "credential=federated" in line:
    if real or lingers:
        print("pod/amp-key-proxy-new")
    if lingers and not real:
        (cluster / "lingers").write_text(str(lingers - 1))
elif line.startswith("logs"):
    print((cluster / "refresher.log").read_text(), end="")
elif line.startswith("rollout status"):
    while (cluster / "hangs").exists() and not real:
        time.sleep(0.05)
    sys.exit(1 if (cluster / "stuck").exists() or (real and not accepted) else 0)
elif line.startswith("exec") and "amp-pii-service" in line:
    def urlopen(request, timeout):
        # The first status in the file is used up; the last one stays.
        status, _, later = (cluster / "probe").read_text().partition(" ")
        if later:
            (cluster / "probe").write_text(later)
        if status != "200":
            body = io.BytesIO(b'{{"type": "error", "error": {{"type": "some_error"}}}}')
            raise urllib.error.HTTPError(request.full_url, int(status), "", {{}}, body)
        answer = io.BytesIO(b'{{"input_tokens": 3}}')
        answer.status = 200
        return answer
    urllib.request.urlopen = urlopen
    exec(arguments[-1])
elif line.startswith("exec") and "amp-sandbox-service" in line:
    for file in sorted((cluster / "configmap").iterdir(), reverse=True):  # name, leaving
        print(file.read_text(), end="")
elif line.startswith("get secrets") or line.startswith("get secret"):
    pass
if line.startswith(("create", "replace")):
    (cluster / "secret").write_text(sys.stdin.read())
"""
HELM = """#!{python}
import os, pathlib, sys, time
cluster = pathlib.Path(os.environ["CLUSTER"])
line = " ".join(sys.argv[1:])
with (cluster / "calls").open("a") as calls:
    calls.write("helm " + line + "\\n")
if (cluster / "locked").exists():
    sys.exit("Error: UPGRADE FAILED: another operation (install/upgrade/rollback) is in progress")
name = "anthropic" if "key-proxy-anthropic.yaml" in line else "mock"
if name == "mock" and (cluster / "slow").exists():
    time.sleep(2)
(cluster / "configmap" / "name").write_text(name)
"""


class Cluster:
    def __init__(self, tmp_path: Path) -> None:
        self.directory = tmp_path / "cluster"
        self.configmap = self.directory / "configmap"
        self.configmap.mkdir(parents=True)
        self.settings = tmp_path / "local" / "claude.env"
        self.state = tmp_path / "state"
        # lib.sh puts AMP's own tools first in PATH.
        tools = self.state / "tools" / "bin"
        tools.mkdir(parents=True)
        (self.state / "kubeconfig").write_text("dummy\n")
        for name, text in (("k3s", K3S), ("helm", HELM)):
            (tools / name).write_text(text.format(python=sys.executable))
            (tools / name).chmod(0o755)
        self.set("up", "")
        self.set("upstream", "mock")
        self.set("kid", "key-one")
        self.set("probe", "200")
        self.set("refresher.log", "")
        self.set("lingers", "0")

    def set(self, name: str, value: str) -> None:
        file = self.configmap / "name" if name == "upstream" else self.directory / name
        file.write_text(value)

    def log(self, fixture: str) -> None:
        """The refresher failed so, and has waited for the next identity token since."""
        waiting = '{"event":"waiting_for_identity_token"}\n'
        self.set("refresher.log", (LOG_LINES / fixture).read_text() + waiting)

    def upstream(self) -> str:
        return (self.configmap / "name").read_text()

    def calls(self) -> list[str]:
        file = self.directory / "calls"
        return file.read_text().splitlines() if file.exists() else []

    def configure(self, text: str = SETUP) -> None:
        self.settings.parent.mkdir(exist_ok=True)
        self.settings.write_text(text)

    def environment(self) -> dict[str, str]:
        return {
            **os.environ,
            "AMP_STATE_DIR": str(self.state),
            "AMP_CLAUDE_ENV": str(self.settings),
            "AMP_UPSTREAM_WAIT_SECONDS": "4",
            "CLUSTER": str(self.directory),
        }

    def run(self, *arguments: str) -> tuple[int, str]:
        done = subprocess.run(  # noqa: S603
            ["/bin/bash", str(SCRIPT), *arguments],
            env=self.environment(),
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    def helm_calls(self) -> int:
        return sum(call.startswith("helm") for call in self.calls())


@pytest.fixture
def cluster(tmp_path: Path) -> Cluster:
    return Cluster(tmp_path)


def test_without_the_setup_it_names_everything_missing_and_changes_nothing(
    cluster: Cluster,
) -> None:
    status, output = cluster.run("claude")

    assert status == 1
    for name in (
        "ANTHROPIC_FEDERATION_RULE_ID",
        "ANTHROPIC_ORGANIZATION_ID",
        "ANTHROPIC_SERVICE_ACCOUNT_ID",
    ):
        assert name in output
    assert "ANTHROPIC_WORKSPACE_ID" not in output  # optional
    assert "docs/real-claude.md" in output
    assert not any(call.startswith("helm") for call in cluster.calls())


def test_it_names_only_what_is_missing_or_malformed(cluster: Cluster) -> None:
    cluster.configure(SETUP.replace(RULE, "svac_wrong-kind").replace(ACCOUNT, ""))

    status, output = cluster.run("claude")

    assert status == 1
    assert "ANTHROPIC_FEDERATION_RULE_ID" in output
    assert "ANTHROPIC_SERVICE_ACCOUNT_ID" in output
    assert "ANTHROPIC_ORGANIZATION_ID" not in output


def test_a_new_cluster_has_a_new_identity_and_it_says_what_to_renew(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("kid", "key-two")

    status, output = cluster.run("claude")

    assert status == 1
    assert "key-one" in output
    assert "key-two" in output
    assert "deploy/upstream.sh identity" in output
    assert "issuer" in output
    assert cluster.upstream() == "mock"
    assert not any(call.startswith("helm") for call in cluster.calls())


def test_identity_prints_what_the_console_asks_for_and_remembers_the_key(
    cluster: Cluster,
) -> None:
    cluster.configure(SETUP.replace("key-one", "key-old"))

    status, output = cluster.run("identity")

    assert status == 0
    assert "https://kubernetes.default.svc.cluster.local" in output
    assert "system:serviceaccount:amp:amp-key-proxy" in output
    assert "https://api.anthropic.com" in output
    # The keys array alone, without its {"keys": ...} wrapper.
    assert '[{"use":"sig","kty":"RSA","kid":"key-one","n":"AQAB"}]' in output.splitlines()
    settings = cluster.settings.read_text()
    assert "AMP_CLUSTER_KEY_ID=key-one\n" in settings
    assert settings.count("AMP_CLUSTER_KEY_ID") == 1
    assert f"ANTHROPIC_FEDERATION_RULE_ID={RULE}\n" in settings  # the rest is kept


def test_identity_starts_the_settings_file_for_the_ids(cluster: Cluster) -> None:
    status, _ = cluster.run("identity")

    assert status == 0
    lines = cluster.settings.read_text().splitlines()
    assert "ANTHROPIC_FEDERATION_RULE_ID=" in lines
    assert "ANTHROPIC_WORKSPACE_ID=" in lines
    assert "AMP_CLUSTER_KEY_ID=key-one" in lines


def test_it_switches_to_real_claude_and_says_that_runs_cost_money(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("accepted", "")

    status, output = cluster.run("claude")

    assert status == 0, output
    assert cluster.upstream() == "anthropic"
    assert "costs money" in output
    [upgrade] = [call for call in cluster.calls() if call.startswith("helm")]
    assert f"federation.ruleId={RULE}" in upgrade
    assert "federation.enabled=true" in upgrade


def test_a_refused_exchange_leaves_the_mock_model_and_names_the_usual_reasons(
    cluster: Cluster,
) -> None:
    cluster.configure()
    cluster.log("refused.jsonl")

    status, output = cluster.run("claude")

    assert status == 1
    assert "401" in output
    assert "platform.claude.com/keys/workload-identity" in output
    # Every usual reason, also those that are not about the cluster's keys.
    for reason in ("keys", "subject", "rule's ID", "archived", "ANTHROPIC_WORKSPACE_ID"):
        assert reason in output
    assert cluster.upstream() == "mock"
    assert "The mock model is the upstream, as before." in output


def test_ids_anthropic_does_not_know_are_named_as_the_reason_not_the_clusters_keys(
    cluster: Cluster,
) -> None:
    # What Anthropic answered to made-up IDs in CI: it never came to judge the identity.
    cluster.configure()
    cluster.log("unknown-ids.jsonl")

    status, output = cluster.run("claude")

    assert status == 1
    assert "400" in output
    assert "claude.env" in output
    assert "issuer" not in output
    assert cluster.upstream() == "mock"
    assert "The mock model is the upstream, as before." in output


def test_no_answer_from_anthropic_leaves_the_mock_model(cluster: Cluster) -> None:
    cluster.configure()
    cluster.log("unreachable.jsonl")

    status, output = cluster.run("claude")

    assert status == 1
    assert "unreachable" in output
    assert cluster.upstream() == "mock"
    assert "The mock model is the upstream, as before." in output


def test_a_token_that_anthropic_does_not_accept_for_the_api_leaves_the_mock_model(
    cluster: Cluster,
) -> None:
    cluster.configure()
    cluster.set("accepted", "")
    cluster.set("probe", "403")

    status, output = cluster.run("claude")

    assert status == 1
    assert "403" in output
    assert cluster.upstream() == "mock"
    assert "The mock model is the upstream, as before." in output


def test_after_the_machine_slept_it_waits_for_the_next_token(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("upstream", "anthropic")
    cluster.set("accepted", "")
    cluster.set("probe", "401 200")  # the old token has expired, then comes the next

    status, output = cluster.run("claude")

    assert status == 0, output
    assert cluster.upstream() == "anthropic"


@pytest.mark.parametrize(
    "line",
    [
        '{"status": 401, "error": "authentication_error"}',
        '{"error":"authentication_error","event":"refresh_failed","status":401}',
    ],
)
def test_the_script_reads_a_field_wherever_it_stands(line: str) -> None:
    code = '. "$1/deploy/lib.sh"; amp_json_field "$2" <<<"$3"'
    for field, value in (("status", "401"), ("error", "authentication_error")):
        done = subprocess.run(  # noqa: S603
            ["/bin/bash", "-c", "AMP_ROOT=$1; " + code, "read", str(ROOT), field, line],
            capture_output=True,
            text=True,
            check=True,
        )
        assert done.stdout == value + "\n"


def test_mock_switches_back_and_restores_the_dummy(cluster: Cluster) -> None:
    cluster.set("upstream", "anthropic")

    status, output = cluster.run("mock")

    assert status == 0, output
    assert cluster.upstream() == "mock"
    # The Secret holds dummy-secret-0000 (base64), whatever was in it.
    assert "credential: ZHVtbXktc2VjcmV0LTAwMDA=" in (cluster.directory / "secret").read_text()
    assert "no cost" in output


@pytest.mark.parametrize(
    ("name", "shown"),
    [("mock", "no cost"), ("ollama", "no cost"), ("anthropic", "costs money")],
)
def test_status_names_the_active_upstream(cluster: Cluster, name: str, shown: str) -> None:
    cluster.set("upstream", name)

    status, output = cluster.run("status")

    assert status == 0
    assert name in output
    assert shown in output


def test_it_does_not_touch_an_ollama_upstream(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("upstream", "ollama")

    status, output = cluster.run("claude")

    assert status == 1
    assert "./setup --upstream mock" in output
    assert cluster.upstream() == "ollama"


def test_without_a_platform_it_says_to_run_setup(cluster: Cluster) -> None:
    (cluster.directory / "up").unlink()

    status, output = cluster.run("claude")

    assert status == 1
    assert "./setup" in output


def test_mock_returns_only_when_the_pod_with_the_token_is_gone(cluster: Cluster) -> None:
    cluster.set("upstream", "anthropic")
    cluster.set("lingers", "2")

    status, output = cluster.run("mock")

    assert status == 0, output
    assert (cluster.directory / "lingers").read_text() == "0"


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_a_second_interrupt_does_not_stop_the_way_back(
    cluster: Cluster, stop: signal.Signals
) -> None:
    cluster.configure()
    cluster.set("slow", "")
    process = subprocess.Popen(  # noqa: S603
        ["/bin/bash", str(SCRIPT), "claude"],
        env={**cluster.environment(), "AMP_UPSTREAM_WAIT_SECONDS": "60"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )

    def interrupt_after(helm_calls: int) -> None:
        deadline = time.monotonic() + 20
        while cluster.helm_calls() < helm_calls:
            assert time.monotonic() < deadline, "helm was not called"
            time.sleep(0.05)
        time.sleep(0.3)
        os.killpg(process.pid, stop)  # as a terminal does: the whole foreground group

    interrupt_after(1)  # while it waits for real Claude
    interrupt_after(2)  # while helm switches back
    output, _ = process.communicate(timeout=60)

    assert process.returncode == 130
    assert cluster.upstream() == "mock"
    assert "switching back to the mock model" in output
    assert "The mock model is the upstream, as before." in output


def amp_run_shows(cluster: Cluster, tmp_path: Path) -> str:
    """What ``amp run`` says before it starts a run, with the sandbox service reading the
    cluster's ConfigMap: the user's second terminal."""
    agents = tmp_path / "agents.toml"
    agents.write_text(
        '[agents.claude-code]\nimage = "microbox-claude"\n'
        'profiles = ["amp-host-service"]\nsecret_source = "key-proxy"\n'
    )
    app = create_app(
        agents_file=agents,
        backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
        store=InMemoryObjectStore(),
        upstream_dir=cluster.configmap,
    )
    err = io.StringIO()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        argv = ["run", "--agent", "claude-code", "--workspace", "file:///nowhere"]
        argv += ["--base", "0" * 40, "--task", "true"]
        main(argv, client=client, out=io.StringIO(), err=err)  # type: ignore[arg-type]
    return err.getvalue()


def test_amp_run_does_not_promise_no_cost_while_a_switch_back_hangs(
    cluster: Cluster, tmp_path: Path
) -> None:
    cluster.set("upstream", "anthropic")
    cluster.set("hangs", "")
    cluster.set("stuck", "")
    switch = subprocess.Popen(  # noqa: S603
        ["/bin/bash", str(SCRIPT), "mock"],
        env=cluster.environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while cluster.upstream() != "mock":  # the release says mock, the old pod still serves
        assert time.monotonic() < deadline
        time.sleep(0.05)

    while_it_hangs = amp_run_shows(cluster, tmp_path)
    (cluster.directory / "hangs").unlink()  # it gives up
    failed = switch.wait(timeout=60)
    after_it_failed = amp_run_shows(cluster, tmp_path)

    assert failed == 1
    for shown in (while_it_hangs, after_it_failed):
        assert "real Claude may still answer" in shown
        assert "cost money" in shown
        assert "deploy/upstream.sh status" in shown
        assert "deploy/upstream.sh mock" in shown
        assert "no cost" not in shown

    (cluster.directory / "stuck").unlink()
    finished, output = cluster.run("mock")
    assert finished == 0, output
    assert "model upstream: mock (scripted answers, no cost)" in amp_run_shows(cluster, tmp_path)


def test_a_switch_to_claude_and_a_refused_one_leave_no_mark(
    cluster: Cluster, tmp_path: Path
) -> None:
    cluster.configure()
    cluster.log("refused.jsonl")
    assert cluster.run("claude")[0] == 1
    assert "no cost" in amp_run_shows(cluster, tmp_path)

    # A switch back that failed, and then real Claude again instead of finishing it.
    (cluster.configmap / "leaving").write_text("anthropic")
    cluster.set("accepted", "")
    assert cluster.run("claude")[0] == 0
    assert [file.name for file in cluster.configmap.iterdir()] == ["name"]


def test_setup_stops_while_a_switch_back_is_not_complete(cluster: Cluster) -> None:
    cluster.set("upstream", "mock")
    (cluster.configmap / "leaving").write_text("anthropic")

    status, output = run_setup(cluster)

    assert status == 1
    assert "real Claude may still answer" in output
    assert "deploy/upstream.sh mock" in output
    assert "docker" not in output


def test_status_does_not_promise_no_cost_while_a_pod_still_holds_the_token(
    cluster: Cluster,
) -> None:
    cluster.set("upstream", "anthropic")
    cluster.set("stuck", "")
    cluster.set("lingers", "1000")
    failed, _ = cluster.run("mock")

    status, output = cluster.run("status")

    assert failed == 1
    assert status == 0
    assert "still holds a real token" in output
    assert "no cost" not in output


@pytest.mark.parametrize("command", ["mock", "claude"])
def test_a_helm_operation_that_was_cut_off_names_the_way_out(
    cluster: Cluster, command: str
) -> None:
    cluster.configure()
    cluster.set("upstream", "anthropic" if command == "mock" else "mock")
    cluster.set("locked", "")

    status, output = cluster.run(command)

    assert status == 1
    assert "another operation" in output
    assert "helm rollback amp-key-proxy --namespace amp" in output


#: ./setup asks docker first thing after the machine checks and stops there without it, so
#: no test run can go on to install anything.
DOCKER_DOWN = "#!/bin/bash\nexit 1\n"


def run_setup(cluster: Cluster) -> tuple[int, str]:
    docker = cluster.state / "tools" / "bin" / "docker"
    docker.write_text(DOCKER_DOWN)
    docker.chmod(0o755)
    done = subprocess.run(  # noqa: S603
        [
            "/bin/bash",
            str(ROOT / "setup"),
            "--non-interactive",
            "--mode",
            "lite",
            "--allow-undersized",
        ],
        env=cluster.environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def test_setup_stops_before_anything_else_while_real_claude_is_on(cluster: Cluster) -> None:
    cluster.set("upstream", "anthropic")

    status, output = run_setup(cluster)

    assert status == 1
    assert "real Claude is the active upstream" in output
    assert "deploy/upstream.sh mock" in output
    assert "docker" not in output


def test_setup_stops_when_it_cannot_tell_the_upstream(cluster: Cluster) -> None:
    cluster.set("forbidden", "")

    status, output = run_setup(cluster)

    assert status == 1
    assert "cannot tell" in output
    assert "docker" not in output


@pytest.mark.parametrize("deployed", ["mock", "", None])
def test_setup_goes_on_with_another_upstream_an_older_platform_or_none(
    cluster: Cluster, deployed: str | None
) -> None:
    if deployed is None:
        (cluster.directory / "up").unlink()
    else:
        cluster.set("upstream", deployed)

    _, output = run_setup(cluster)

    assert "real Claude" not in output
    assert "docker is installed but its daemon cannot be reached" in output
