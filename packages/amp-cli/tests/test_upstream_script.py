"""``deploy/upstream.sh`` switches the platform to real Claude and back (docs/real-claude.md),
with stand-ins for k3s and helm: what it says when something is missing, and that no
failure leaves the platform on anything but the mock model."""

import base64
import io
import os
import pty
import secrets
import select
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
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

#: The driver that types a key at a terminal and looks where it turns up; evidence.sh uses it
#: on a real cluster.
TYPE_KEY = ROOT / ".github" / "ci-evidence" / "type_key.py"
KEY_LEAKED = 99
#: The Secret that holds one's own API key, and only while it is in use.
OWN_KEY = "amp-own-api-key"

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
#: back; with ``stuck`` the key proxy's new pod never gets ready. ``hangs`` names the call that
#: does not return while that file is there: a part of "<upstream>: <call>$". ``configmap``
#: holds the files of the ConfigMap amp-key-proxy-upstream, as the sandbox service's volume
#: shows them; ``secrets`` one file per Secret, with its value. With ``anthropic-knows`` the
#: probe is answered as Anthropic answers a key: 200 for the one in that file, 401 for any
#: other in the Secret.
#: ``old-pods`` is how many more times a pod without a real credential is still there after a
#: switch to real Claude; ``refuses-token`` is Anthropic's status for the federated token once
#: they are gone. With ``failed-pod`` a pod with a real credential and one without have ended as
#: Failed and stay listed; with ``sandbox-late`` the sandbox service never shows a new name.
#: Ctrl-C ends both stand-ins at once, as a program that does not handle the signal: Python's own
#: way takes longer, and hides what the script does in that time.
K3S = """#!{python}
import signal
signal.signal(signal.SIGINT, signal.SIG_DFL)
import base64, io, json, os, pathlib, sys, time, urllib.error, urllib.request
cluster = pathlib.Path(os.environ["CLUSTER"])
arguments = sys.argv[2:]
line = " ".join(arguments)
with (cluster / "calls").open("a") as calls:
    calls.write(line + "\\n")
upstream = (cluster / "configmap" / "name").read_text()
real = upstream == "anthropic"
def hangs():
    file = cluster / "hangs"
    return file.exists() and file.read_text() in f"{{upstream}}: {{line}}$"
while hangs():
    time.sleep(0.05)
accepted = (cluster / "accepted").exists()
lingers = int((cluster / "lingers").read_text())
own_key = cluster / "secrets" / "amp-own-api-key"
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
elif "get pods" in line and "!amp.pmkdev.github.io/credential" in line:
    old_pods = int((cluster / "old-pods").read_text())
    if (cluster / "failed-pod").exists() and "status.phase!=Failed" not in line:
        print("pod/amp-key-proxy-evicted")
    if old_pods or not real:
        print("pod/amp-key-proxy-old")
    if real:
        (cluster / "old-pods").write_text(str(max(0, old_pods - 1)))
elif "get pods" in line and "amp.pmkdev.github.io/credential" in line:
    if (cluster / "failed-pod").exists() and "status.phase!=Failed" not in line:
        print("pod/amp-key-proxy-evicted")
    if real or lingers:
        print("pod/amp-key-proxy-new")
    if lingers and not real:
        (cluster / "lingers").write_text(str(lingers - 1))
elif line.startswith("logs"):
    print((cluster / "refresher.log").read_text(), end="")
elif line.startswith("rollout status"):
    sys.exit(1 if (cluster / "stuck").exists() or (real and not accepted) else 0)
elif line.startswith("exec") and "amp-pii-service" in line:
    def urlopen(request, timeout):
        # The first status in the file is used up; the last one stays.
        status, _, later = (cluster / "probe").read_text().partition(" ")
        knows = cluster / "anthropic-knows"
        old_pods = int((cluster / "old-pods").read_text())
        if status == "200" and own_key.exists() and knows.exists() and not old_pods:
            status = "200" if own_key.read_text() == knows.read_text() else "401"
        refuses = cluster / "refuses-token"
        if refuses.exists() and not old_pods:
            status = refuses.read_text()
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
    if (cluster / "sandbox-late").exists():
        sys.exit("the old name")
    for file in sorted((cluster / "configmap").iterdir(), reverse=True):  # name, leaving
        print(file.read_text(), end="")
elif line.startswith("get secret "):
    if (cluster / "forbidden-secrets").exists():
        sys.exit("Error from server (Forbidden)")
    [name] = [word for word in arguments if word.startswith("amp-")]
    if (cluster / "secrets" / name).exists():
        print("secret/" + name)
    elif "--ignore-not-found" not in line:
        sys.exit("Error from server (NotFound)")
elif line.startswith("delete secret "):
    if (cluster / "forbidden-secrets").exists():
        sys.exit("Error from server (Forbidden)")
    [name] = [word for word in arguments if word.startswith("amp-")]
    (cluster / "secrets" / name).unlink(missing_ok=True)
if line.startswith(("create", "replace")):
    manifest = dict(entry.strip().split(": ") for entry in sys.stdin if ": " in entry)
    value = base64.b64decode(manifest["credential"]).decode()
    (cluster / "secrets" / manifest["name"]).write_text(value)
"""
HELM = """#!{python}
import signal
signal.signal(signal.SIGINT, signal.SIG_DFL)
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
        self.secrets = self.directory / "secrets"
        self.secrets.mkdir()
        (self.secrets / "amp-model-credential").write_text("dummy-secret-0000")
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
        self.set("old-pods", "0")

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

    def run(self, *arguments: str, **environment: str) -> tuple[int, str]:
        done = subprocess.run(  # noqa: S603
            ["/bin/bash", str(SCRIPT), *arguments],
            env={**self.environment(), **environment},
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    def stored(self) -> dict[str, str]:
        """The value of every Secret."""
        return {file.name: file.read_text() for file in self.secrets.iterdir()}

    def type_key(self, typed: str, *prefix: str, **environment: str) -> tuple[int, str]:
        """``deploy/upstream.sh claude-key`` typed into a shell at a terminal, and the key
        when it asks; ``prefix`` stands before the command. Fails when the key is seen in
        the arguments or the environment of any process, on the terminal, in the shell's
        history, or in a file but the Secret."""
        scratch = self.state / "tmp"
        scratch.mkdir(exist_ok=True)
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(TYPE_KEY), *prefix, str(SCRIPT), "claude-key"],
            env={**self.environment(), "TMPDIR": str(scratch), **environment},
            input=typed,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode != KEY_LEAKED, done.stderr
        forms = (typed.encode(), base64.b64encode(typed.encode()))
        for file in self.directory.parent.rglob("*"):
            expected = file == self.secrets / OWN_KEY or file.name == "anthropic-knows"
            if len(typed) > 1 and file.is_file() and not expected:
                assert not any(form in file.read_bytes() for form in forms), file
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
    assert "The mock model is the upstream now." in output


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
    assert "The mock model is the upstream now." in output


def test_no_answer_from_anthropic_leaves_the_mock_model(cluster: Cluster) -> None:
    cluster.configure()
    cluster.log("unreachable.jsonl")

    status, output = cluster.run("claude")

    assert status == 1
    assert "unreachable" in output
    assert cluster.upstream() == "mock"
    assert "The mock model is the upstream now." in output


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
    assert "The mock model is the upstream now." in output


def test_the_mock_models_last_answer_does_not_make_a_refused_token_right(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("accepted", "")
    cluster.set("old-pods", "2")  # it still answers, and with 200
    cluster.set("refuses-token", "403")

    # It ends with the refusal. On a busy machine the old pod's two answers can use up 4 s.
    status, output = cluster.run("claude", AMP_UPSTREAM_WAIT_SECONDS="30")

    assert status == 1
    assert "does not accept it for the API (HTTP 403)" in output
    assert cluster.upstream() == "mock"


def test_an_old_pod_that_does_not_end_is_named_not_anthropic(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("accepted", "")
    cluster.set("old-pods", "1000")

    status, output = cluster.run("claude")

    assert status == 1
    assert "the key proxy's old pod did not end" in output
    assert "Anthropic gave a token" not in output
    assert cluster.upstream() == "mock"


def test_a_pod_that_ended_as_failed_blocks_no_switch(cluster: Cluster) -> None:
    # An evicted pod stays listed, but its containers, and what they held, are gone.
    cluster.configure()
    cluster.set("accepted", "")
    cluster.set("failed-pod", "")

    to_claude, output = cluster.run("claude")
    assert to_claude == 0, output
    back, output = cluster.run("mock")

    assert back == 0, output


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
    (cluster.secrets / "amp-model-credential").write_text("something else")

    status, output = cluster.run("mock")

    assert status == 0, output
    assert cluster.upstream() == "mock"
    # The dummy again, whatever was in it.
    assert cluster.stored() == {"amp-model-credential": "dummy-secret-0000"}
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


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT])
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

    assert process.returncode == {signal.SIGHUP: 129, signal.SIGQUIT: 131}.get(stop, 130)
    assert cluster.upstream() == "mock"
    assert "switching back to the mock model" in output
    assert "The mock model is the upstream now." in output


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
    cluster.set("hangs", "mock: rollout status")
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
    assert "still holds a real credential" in output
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


# --- One's own API key --------------------------------------------------------------------


@pytest.fixture
def key(cluster: Cluster) -> str:
    """A made-up key that Anthropic's stand-in accepts. New each time, so that no other
    process on the machine happens to hold it."""
    made_up = f"sk-ant-api03-dummy-{secrets.token_hex(16)}"
    cluster.set("anthropic-knows", made_up)
    cluster.set("accepted", "")
    return made_up


def test_ones_own_key_switches_to_real_claude_and_is_only_in_its_secret(
    cluster: Cluster, key: str
) -> None:
    status, output = cluster.type_key(key)

    assert status == 0, output
    assert cluster.upstream() == "anthropic"
    assert cluster.stored() == {OWN_KEY: key, "amp-model-credential": "dummy-secret-0000"}
    [upgrade] = [call for call in cluster.calls() if call.startswith("helm")]
    assert "ownKey.enabled=true" in upgrade
    assert "credential.header=x-api-key" in upgrade
    assert "costs money" in output
    assert "deploy/upstream.sh mock" in output


def test_a_wrong_key_says_so_and_leaves_the_mock_model_and_no_key(
    cluster: Cluster, key: str
) -> None:
    status, output = cluster.type_key(key[:-4] + "0000")

    assert status == 1
    assert "Anthropic does not accept this key" in output
    assert "platform.claude.com/settings/keys" in output
    assert "The mock model is the upstream now." in output
    assert cluster.upstream() == "mock"
    assert cluster.stored() == {"amp-model-credential": "dummy-secret-0000"}
    assert [file.name for file in cluster.configmap.iterdir()] == ["name"]


def test_the_mock_models_last_answer_does_not_make_a_wrong_key_right(
    cluster: Cluster, key: str
) -> None:
    cluster.set("old-pods", "2")  # it still answers, and with 200

    # It ends with the refusal. On a busy machine the old pod's two answers can use up 4 s.
    status, output = cluster.type_key(key[:-4] + "0000", AMP_UPSTREAM_WAIT_SECONDS="30")

    assert status == 1
    assert "Anthropic does not accept this key" in output
    assert cluster.upstream() == "mock"


def test_an_old_pod_that_does_not_end_is_named_not_anthropic_with_ones_own_key_either(
    cluster: Cluster, key: str
) -> None:
    cluster.set("old-pods", "1000")

    status, output = cluster.type_key(key)

    assert status == 1
    assert "the key proxy's old pod did not end" in output
    assert "Anthropic did not confirm" not in output
    assert cluster.upstream() == "mock"
    assert cluster.stored() == {"amp-model-credential": "dummy-secret-0000"}


@pytest.mark.parametrize(
    ("answers", "accepted"), [("502 None 200", True), ("400", False), ("502", False)]
)
def test_only_anthropics_answer_decides_about_the_key(
    cluster: Cluster, key: str, answers: str, accepted: bool
) -> None:
    cluster.set("probe", answers.replace("None", "503"))

    status, output = cluster.type_key(key, AMP_UPSTREAM_WAIT_SECONDS="8")

    assert (status == 0) == accepted, output
    assert cluster.upstream() == ("anthropic" if accepted else "mock")
    assert (OWN_KEY in cluster.stored()) == accepted
    if not accepted:
        assert f"HTTP {answers}" in output


def test_a_shell_that_traces_and_exports_everything_does_not_spread_the_key(
    cluster: Cluster, key: str
) -> None:
    # Every variable of the script exported to every child, every command printed; and the
    # variable's own name already in the environment.
    status, output = cluster.type_key(key, "env", "SHELLOPTS=allexport:xtrace", "key=dummy")

    assert status == 0, output
    assert "+ " in output  # it was traced


def run_without_a_terminal(cluster: Cluster, *arguments: str, stdin: str, **environment: str):
    return subprocess.run(  # noqa: S603
        ["/bin/bash", str(SCRIPT), *arguments],
        env={**cluster.environment(), **environment},
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        start_new_session=True,
    )


def test_the_key_comes_from_a_terminal_and_from_nowhere_else(cluster: Cluster, key: str) -> None:
    done = run_without_a_terminal(cluster, "claude-key", stdin=key + "\n", ANTHROPIC_API_KEY=key)

    assert done.returncode == 1
    assert "terminal" in done.stderr
    assert cluster.helm_calls() == 0
    assert OWN_KEY not in cluster.stored()


def test_a_key_as_an_argument_is_refused_and_not_repeated(cluster: Cluster, key: str) -> None:
    done = run_without_a_terminal(cluster, "claude-key", key, stdin="")

    assert done.returncode == 1
    assert "history" in done.stderr
    assert "create a new one" in done.stderr
    assert key not in done.stdout + done.stderr
    assert cluster.calls() == []


@pytest.mark.parametrize("kind", ["sk-ant-oat01-", "sk-ant-admin01-", "something else; ", ""])
def test_what_is_not_an_api_key_changes_nothing(cluster: Cluster, kind: str) -> None:
    status, output = cluster.type_key(kind and f"{kind}dummy-{secrets.token_hex(16)}")

    assert status == 1
    assert "nothing is changed" in output
    assert cluster.helm_calls() == 0
    assert cluster.stored() == {"amp-model-credential": "dummy-secret-0000"}


def test_ctrl_c_at_the_prompt_changes_nothing(cluster: Cluster) -> None:
    status, _ = cluster.type_key("\x03")

    assert status == 130
    assert cluster.helm_calls() == 0
    assert [file.name for file in cluster.configmap.iterdir()] == ["name"]


def test_switching_back_removes_the_key_and_says_that_this_does_not_end_it(
    cluster: Cluster, key: str
) -> None:
    assert cluster.type_key(key)[0] == 0

    status, output = cluster.run("mock")

    assert status == 0, output
    assert cluster.stored() == {"amp-model-credential": "dummy-secret-0000"}
    assert "does not end it" in output
    assert key not in output


def test_a_switch_back_that_is_cut_off_has_removed_the_key_already(
    cluster: Cluster, key: str
) -> None:
    assert cluster.type_key(key)[0] == 0
    cluster.set("locked", "")

    status, _ = cluster.run("mock")
    _, shown = cluster.run("status")

    assert status == 1
    assert cluster.stored() == {"amp-model-credential": "dummy-secret-0000"}
    assert "costs money" in shown  # the old pod goes on with its copy


def test_a_helm_that_cannot_switch_leaves_no_key_and_no_promise(cluster: Cluster, key: str) -> None:
    cluster.set("locked", "")

    status, output = cluster.type_key(key)
    _, shown = cluster.run("status")

    assert status == 1
    assert "helm rollback amp-key-proxy --namespace amp" in output
    assert OWN_KEY not in cluster.stored()
    assert "not complete" in shown
    assert "no cost" not in shown


def test_status_says_that_ones_own_key_is_in_use(cluster: Cluster, key: str) -> None:
    assert "your own API key" not in cluster.run("status")[1]
    assert cluster.type_key(key)[0] == 0

    status, output = cluster.run("status")

    assert status == 0
    assert "costs money" in output
    assert "your own API key" in output


def test_a_key_that_is_left_behind_is_never_no_cost(cluster: Cluster) -> None:
    (cluster.secrets / OWN_KEY).write_text("dummy-left-behind-0000")

    _, output = cluster.run("status")

    assert "deploy/upstream.sh mock" in output
    assert "no cost" not in output


@pytest.mark.parametrize("state", ["anthropic", "ollama", "leaving"])
def test_it_asks_for_no_key_unless_the_mock_model_is_active(
    cluster: Cluster, key: str, state: str
) -> None:
    if state == "leaving":
        (cluster.configmap / "leaving").write_text("anthropic")
    else:
        cluster.set("upstream", state)

    done = run_without_a_terminal(cluster, "claude-key", stdin="")

    assert done.returncode == 1
    assert "mock" in done.stderr
    assert "terminal" not in done.stderr
    assert cluster.helm_calls() == 0


def test_the_way_without_a_key_does_not_start_over_ones_own_key(cluster: Cluster, key: str) -> None:
    cluster.configure()
    assert cluster.type_key(key)[0] == 0

    status, output = cluster.run("claude")

    assert status == 1
    assert "deploy/upstream.sh mock" in output
    assert cluster.stored()[OWN_KEY] == key


# --- Interrupted --------------------------------------------------------------------------


class Terminal:
    """An interactive shell at a terminal, as a person has it in front of them."""

    def __init__(self, cluster: Cluster) -> None:
        self.shown = ""
        self.shell_waits = 0
        self.device, inner = pty.openpty()
        self.shell = subprocess.Popen(
            [
                "/usr/bin/setsid",
                "--ctty",
                "/bin/bash",
                "--noprofile",
                "--norc",
                "--noediting",
                "-i",
            ],
            stdin=inner,
            stdout=inner,
            stderr=inner,
            env={**cluster.environment(), "AMP_UPSTREAM_WAIT_SECONDS": "60", "PS1": "[shell] "},
        )
        os.close(inner)
        self.until(lambda: "[shell] " in self.shown, "the shell starts")

    def read(self) -> None:
        while select.select([self.device], [], [], 0.02)[0]:
            self.shown += os.read(self.device, 65536).decode(errors="replace")

    def until(self, condition: Callable[[], bool], what: str, seconds: float = 30) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, f"{what}: not within {seconds} s\n{self.shown}"
            self.read()

    def type(self, text: str) -> None:
        os.write(self.device, text.encode())

    def run(self, command: str) -> None:
        self.shell_waits = self.shown.count("[shell] ")
        self.type(command + "\n")

    def ended(self) -> bool:
        """The shell shows its prompt again."""
        return self.shown.count("[shell] ") > self.shell_waits

    def echoes(self) -> bool:
        return bool(termios.tcgetattr(self.device)[3] & termios.ECHO)

    def signal(self, number: signal.Signals) -> None:
        """To the whole foreground job, as the terminal's own keys do."""
        os.killpg(os.tcgetpgrp(self.device), number)

    def enter_key(self, key: str) -> None:
        self.until(lambda: "API key (not shown)" in self.shown and not self.echoes(), "it asks")
        self.type(key + "\n")

    def close(self) -> None:
        if self.device >= 0:
            os.close(self.device)
            self.device = -1
        self.shell.wait(timeout=20)


@pytest.fixture
def terminal(cluster: Cluster) -> Iterator[Terminal]:
    opened = Terminal(cluster)
    yield opened
    opened.close()


def eventually(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.05)


DUMMY_ONLY = {"amp-model-credential": "dummy-secret-0000"}


@pytest.mark.parametrize("away", ["ctrl-z", "stop"])
def test_who_leaves_the_prompt_and_comes_back_still_types_the_key_unseen(
    cluster: Cluster, key: str, terminal: Terminal, away: str
) -> None:
    terminal.run(f"{SCRIPT} claude-key")
    terminal.until(lambda: not terminal.echoes(), "it asks for the key")
    if away == "ctrl-z":
        terminal.type("\x1a")
    else:
        terminal.signal(signal.SIGSTOP)  # no program can ignore this one
        terminal.until(terminal.ended, "the shell takes over")
    time.sleep(0.5)
    terminal.read()
    if terminal.ended():  # suspended: the shell has its terminal back, with echo
        terminal.run("fg")
        time.sleep(1)

    terminal.type(key + "\n")
    terminal.until(terminal.ended, "the switch ends")

    assert key not in terminal.shown
    assert away != "ctrl-z" or "Stopped" not in terminal.shown
    assert cluster.stored()[OWN_KEY] == key  # it was typed, and taken
    assert terminal.echoes()


@pytest.mark.parametrize("command", ["claude-key", "claude"])
@pytest.mark.parametrize("stop", ["\x03", "\x1c", signal.SIGTERM])
def test_until_it_says_that_real_claude_is_on_an_interrupt_goes_back(
    cluster: Cluster, key: str, terminal: Terminal, command: str, stop: str | signal.Signals
) -> None:
    cluster.configure()
    cluster.set("sandbox-late", "")
    terminal.run(f"{SCRIPT} {command}")
    if command == "claude-key":
        terminal.enter_key(key)
    waits = "exec --namespace amp deploy/amp-sandbox-service"
    terminal.until(lambda: any(waits in call for call in cluster.calls()), "Anthropic accepts it")
    (cluster.directory / "sandbox-late").unlink()

    if isinstance(stop, str):
        terminal.type(stop)
    else:
        terminal.signal(stop)
    terminal.until(terminal.ended, "the switch ends")

    assert cluster.upstream() == "mock"
    assert cluster.stored() == DUMMY_ONLY
    assert "The mock model is the upstream now." in terminal.shown
    assert "costs money" not in terminal.shown.split("switching back")[1]


def test_it_does_not_say_as_before_when_real_claude_was_on_before(cluster: Cluster) -> None:
    cluster.configure()
    cluster.set("upstream", "anthropic")
    cluster.log("refused.jsonl")

    status, output = cluster.run("claude")

    assert status == 1
    assert cluster.upstream() == "mock"
    assert "The mock model is the upstream now." in output
    assert "as before" not in output


def test_ctrl_c_goes_back_and_says_so_also_when_it_ends_the_reader_of_the_output(
    cluster: Cluster, key: str, terminal: Terminal, tmp_path: Path
) -> None:
    cluster.set("probe", "502")  # the test call has no answer yet
    cluster.set("slow", "")
    terminal.run(f"{SCRIPT} claude-key 2>&1 | tee {tmp_path / 'log'}")
    terminal.enter_key(key)
    terminal.until(lambda: cluster.helm_calls() == 1, "it switches")
    time.sleep(0.5)

    terminal.type("\x03")
    terminal.until(terminal.ended, "the switch ends")
    terminal.until(lambda: "is the upstream now." in terminal.shown, "it says so")

    assert cluster.upstream() == "mock"
    assert cluster.stored() == DUMMY_ONLY
    assert "could not switch back" not in terminal.shown


def test_a_reader_of_the_output_that_goes_away_ends_the_switch_not_the_way_back(
    cluster: Cluster, key: str, terminal: Terminal
) -> None:
    terminal.run(f"{SCRIPT} claude-key 2>&1 | grep -m 1 'asking Anthropic'")
    terminal.until(lambda: not terminal.echoes(), "it asks for the key")
    terminal.type(key + "\n")
    terminal.until(terminal.ended, "the switch ends")

    assert cluster.upstream() == "mock"
    assert cluster.stored() == DUMMY_ONLY
    assert "The mock model is the upstream now." in terminal.shown


@pytest.mark.parametrize("stop", ["\x03", "\x1c", signal.SIGTERM, signal.SIGHUP])
def test_an_interrupt_at_the_prompt_changes_nothing_and_gives_the_echo_back(
    cluster: Cluster, terminal: Terminal, stop: str | signal.Signals
) -> None:
    terminal.run(f"{SCRIPT} claude-key")
    terminal.until(lambda: not terminal.echoes(), "it asks for the key")
    if isinstance(stop, str):
        terminal.type(stop)
    else:
        terminal.signal(stop)
    terminal.until(terminal.ended, "it ends")

    assert terminal.echoes()
    assert cluster.helm_calls() == 0
    assert cluster.stored() == DUMMY_ONLY


def test_a_terminal_that_is_closed_leaves_no_key(
    cluster: Cluster, key: str, terminal: Terminal
) -> None:
    cluster.set("probe", "502")
    terminal.run(f"{SCRIPT} claude-key")
    terminal.enter_key(key)
    terminal.until(lambda: cluster.helm_calls() == 1, "it switches")
    assert OWN_KEY in cluster.stored()

    terminal.close()

    eventually(lambda: cluster.stored() == DUMMY_ONLY, "the key is still there")
    eventually(lambda: cluster.upstream() == "mock", "real Claude is still on")
    eventually(lambda: not (cluster.configmap / "leaving").exists(), "the switch back ended early")


def test_a_switch_that_is_killed_is_named_and_can_be_undone(
    cluster: Cluster, key: str, terminal: Terminal
) -> None:
    cluster.set("probe", "502")
    terminal.run(f"{SCRIPT} claude-key")
    terminal.enter_key(key)
    # Nothing can run after a kill -9, so it has to have said before what to do.
    said = "switch back with deploy/upstream.sh mock"
    terminal.until(lambda: said in terminal.shown, "it says what to do")
    before = terminal.shown
    # Past the upgrade: the helm stand-in logs its call before it changes the upstream.
    terminal.until(lambda: cluster.upstream() == "anthropic", "it switches")
    terminal.signal(signal.SIGKILL)
    terminal.until(terminal.ended, "it is killed")

    assert "deploy/upstream.sh status" in before
    assert "your own API key, stored in this cluster" in cluster.run("status")[1]
    assert cluster.run("mock")[0] == 0
    assert cluster.stored() == DUMMY_ONLY


def test_a_switch_back_that_is_interrupted_says_that_it_is_not_complete(
    cluster: Cluster, terminal: Terminal
) -> None:
    cluster.set("upstream", "anthropic")
    cluster.set("slow", "")
    terminal.run(f"{SCRIPT} mock 2>&1 | tee /dev/null")
    terminal.until(lambda: cluster.helm_calls() == 1, "it switches back")

    terminal.type("\x03")
    terminal.until(terminal.ended, "it ends")
    terminal.until(lambda: "not complete" in terminal.shown, "it says so")

    assert "real Claude may still answer" in terminal.shown
    assert "deploy/upstream.sh mock" in terminal.shown.split("not complete")[1]


#: Calls whose own output the script throws away, each with the upstream at that time.
ROLLOUT = "anthropic: rollout status"
SANDBOX_SERVICE = "anthropic: annotate pods"
KEYS_SECRET = f"mock: get secret --namespace amp {OWN_KEY}$"


#: A `tee` that the same Ctrl-C ends, but a moment later: the pipe still takes what the script
#: writes, and nobody reads it. On a busy machine a real one does that now and then.
DYING_READER = """ 2>&1 | bash -c 'trap "sleep 1; exit" INT TERM; while :; do sleep 0.1; done'"""


def waits_in(cluster: Cluster, call: str) -> bool:
    last = f"{cluster.upstream()}: {''.join(cluster.calls()[-1:])}$"
    return call in last


@pytest.mark.parametrize("way_back", ["works", "fails"])
@pytest.mark.parametrize(
    ("command", "during", "stop"),
    [
        ("claude-key", ROLLOUT, "\x03"),
        ("claude-key", ROLLOUT, signal.SIGTERM),
        ("claude-key 2>&1 | tee /dev/null", ROLLOUT, "\x03"),
        ("claude-key", SANDBOX_SERVICE, "\x03"),
        ("claude-key", KEYS_SECRET, "\x03"),
        ("claude", ROLLOUT, "\x03"),
        ("claude", SANDBOX_SERVICE, "\x03"),
    ],
)
def test_an_interrupt_while_a_call_without_output_runs_still_says_how_it_ended(
    cluster: Cluster,
    key: str,
    terminal: Terminal,
    command: str,
    during: str,
    stop: str | signal.Signals,
    way_back: str,
) -> None:
    cluster.configure()
    cluster.set("hangs", during)
    terminal.run(f"{SCRIPT} {command}")
    if command.startswith("claude-key"):
        terminal.until(lambda: not terminal.echoes(), "it asks for the key")
        terminal.type(key + "\n")
    terminal.until(lambda: waits_in(cluster, during), "it waits")
    upstream = cluster.upstream()
    if way_back == "fails":
        cluster.set("locked", "")

    if isinstance(stop, str):
        terminal.type(stop)
    else:
        terminal.signal(stop)
    terminal.until(terminal.ended, "the switch ends")

    if way_back == "works":
        assert cluster.upstream() == "mock"
        assert "The mock model is the upstream now." in terminal.shown
    else:
        assert cluster.upstream() == upstream
        assert "real Claude may still answer" in terminal.shown
        assert "deploy/upstream.sh mock" in terminal.shown.split("real Claude may still answer")[1]
    assert cluster.stored() == DUMMY_ONLY


@pytest.mark.parametrize("stop", ["\x03", signal.SIGTERM])
@pytest.mark.parametrize(
    "reader",
    ["", " 2>&1 | tee /dev/null", DYING_READER],
    ids=["terminal", "tee", "dying reader"],
)
@pytest.mark.parametrize(
    "during",
    ["mock: rollout status", "anthropic: get secret --namespace amp amp-model-credential$"],
)
def test_a_switch_back_interrupted_while_a_call_without_output_runs_says_so(
    cluster: Cluster, terminal: Terminal, during: str, reader: str, stop: str | signal.Signals
) -> None:
    cluster.set("upstream", "anthropic")
    cluster.set("hangs", during)
    terminal.run(f"{SCRIPT} mock{reader}")
    terminal.until(lambda: waits_in(cluster, during), "it waits")

    if isinstance(stop, str):
        terminal.type(stop)
    else:
        terminal.signal(stop)
    terminal.until(terminal.ended, "it ends")
    terminal.until(lambda: "not complete" in terminal.shown, "it says so", seconds=5)

    assert "real Claude may still answer" in terminal.shown
    assert "deploy/upstream.sh mock" in terminal.shown.split("not complete")[1]


def test_a_switch_back_that_fails_says_so_also_when_nobody_reads_its_output(
    cluster: Cluster, terminal: Terminal
) -> None:
    cluster.set("upstream", "anthropic")
    cluster.set("hangs", "anthropic: patch configmap")
    cluster.set("locked", "")
    terminal.run(f"{SCRIPT} mock 2>&1 | sleep 0")
    terminal.until(lambda: waits_in(cluster, "anthropic: patch configmap"), "it switches back")
    time.sleep(0.5)  # the reader has gone
    (cluster.directory / "hangs").unlink()
    terminal.until(terminal.ended, "it ends")

    assert cluster.upstream() == "anthropic"
    assert "real Claude may still answer" in terminal.shown
    assert "deploy/upstream.sh mock" in terminal.shown.split("real Claude may still answer")[1]


def test_what_the_way_back_says_is_seen_also_when_nobody_reads_the_output(
    cluster: Cluster, key: str, terminal: Terminal
) -> None:
    cluster.set("hangs", ROLLOUT)
    terminal.run(f"{SCRIPT} claude-key{DYING_READER}")
    terminal.until(lambda: not terminal.echoes(), "it asks for the key")
    terminal.type(key + "\n")
    terminal.until(lambda: waits_in(cluster, ROLLOUT), "it waits")

    terminal.type("\x03")
    terminal.until(terminal.ended, "the switch ends")

    assert "switching back to the mock model" in terminal.shown
    assert "Your API key is out of the cluster, which does not end it" in terminal.shown
    assert "The mock model is the upstream now." in terminal.shown
    assert key not in terminal.shown
    assert base64.b64encode(key.encode()).decode() not in terminal.shown


@pytest.mark.parametrize("closed", [">&-", "2>&-", ">&- 2>&-"])
def test_mock_switches_back_also_with_its_output_closed(cluster: Cluster, closed: str) -> None:
    cluster.set("upstream", "anthropic")

    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", f'"$0" mock {closed}', str(SCRIPT)],
        env=cluster.environment(),
        capture_output=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert cluster.upstream() == "mock"
    assert not (cluster.configmap / "leaving").exists()


def test_a_switch_back_goes_on_when_its_terminal_is_closed(
    cluster: Cluster, terminal: Terminal
) -> None:
    cluster.set("upstream", "anthropic")
    (cluster.secrets / OWN_KEY).write_text("dummy-own-key-0000")
    cluster.set("slow", "")
    terminal.run(f"{SCRIPT} mock")
    terminal.until(lambda: cluster.helm_calls() == 1, "it switches back")

    terminal.close()

    eventually(lambda: cluster.upstream() == "mock", "real Claude is still on")
    eventually(lambda: not (cluster.configmap / "leaving").exists(), "it is not complete")
    assert cluster.stored() == DUMMY_ONLY
