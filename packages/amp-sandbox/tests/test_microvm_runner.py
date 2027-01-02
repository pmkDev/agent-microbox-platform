"""The microVM backend's runner (T1): what runs in the run pod, with a stand-in microbox.

The stand-in is a script that behaves like ``microbox run --json`` at its interface: it
writes an event file and, for a task that succeeds, a patch into ``--events-dir`` and
prints the one-line JSON summary. What the real microbox does inside the box is T2's
(``t2_microvm_backend.py``).
"""

import ctypes
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Generator
from pathlib import Path
from typing import cast

import pytest
from amp_sandbox.backend import STOPPED_MESSAGE
from amp_sandbox.microvm_runner import (
    MODEL_BASE_URL,
    MODEL_KEY,
    RECORDED_BY,
    RunInput,
    Runner,
    agent_command,
    confinement,
    parse_result,
    relabel,
    result_line,
    wait_for_policy,
)
from amp_sandbox.testing.contract import commit_all, make_repeating_repository
from amp_sandbox.workspace import bundle_start_commit

FAKE_MICROBOX = r"""
import json, os, re, subprocess, sys, time
args = sys.argv[1:]
log = os.environ["HOME"] + "/../microbox-calls.jsonl"
with open(log, "a") as calls:
    calls.write(json.dumps(args) + "\n")
group = os.environ["HOME"] + "/../box-group"
if args[:2] == ["stop", "--all"]:
    try:
        os.killpg(int(open(group).read()), 0)
    except (FileNotFoundError, ProcessLookupError):
        pass
    else:
        # As microbox reports a box that it could not destroy while a killed box still gives
        # back its memory.
        failed = [{"box_id": "box-1", "error": "cannot prove runtime ownership"}]
        print(json.dumps({"schema_version": 1, "stopped": [], "failed": failed}))
        sys.exit(1)
    if os.path.exists(group + "-stays"):
        print("a line on stderr\x1b[31m " + "x" * 9000, file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"schema_version": 1, "stopped": ["box-1"], "failed": []}))
    sys.exit(0)
task = args[args.index("--task") + 1].split("/bin/sh -c ")[-1]  # what the caller gave
events_dir = args[args.index("--events-dir") + 1]
run_id = "20261220T120000Z-00000000000000aa"
events = os.path.join(events_dir, run_id + ".jsonl")
def record(event_type, **fields):
    with open(events, "a") as out:
        record = {"schema_version": 1, "run_id": run_id, "ts": "2026-12-20T12:00:00.000Z"}
        out.write(json.dumps({**record, "type": event_type, **fields}) + "\n")
base = args[args.index("--base") + 1]
policy = {"profiles": ["amp-forwarder"], "project_policy": {"commit": base}}
record("run_started", policy=policy)
toolchains = [args[i + 1] for i, arg in enumerate(args) if arg == "--toolchain"]
if "python@3.13.1" in toolchains:
    error = "toolchain `python@3.13.1` is not available in this build (available: python@3.13.18)"
    record("run_finished", status="toolchain_rejected", exit_code=11, error=error, duration_ms=1,
           denials={"dns": 0, "tcp": 0, "secret_violation": 0})
    print(json.dumps({"schema_version": 1, "run_id": run_id, "status": "toolchain_rejected",
                      "exit_code": 11, "events_file": events, "patch_file": None, "error": error}))
    sys.exit(11)
# What agent-microbox says when cosign did not get a bundle or a signature, and when it did
# and the signature is wrong.
box = "toolchain `rust@1.97.0` (ghcr.io/x@sha256:0) cannot be used: "
starts = len(open(log).readlines())
for marker, error in (
    ("save-hangs", box + "cosign did not finish within 600 s (INV-04)"),
    ("save-breaks", box + "cosign could not fetch it: Error: unexpected EOF (INV-04)"),
    ("verify-hangs", "signature check of ghcr.io/x@sha256:0 failed: cosign did not finish"
                     " within 120 s. Only images signed by y are booted (INV-02)"),
    ("unsigned", "signature check of ghcr.io/x@sha256:0 failed: cosign refused the signature:"
                 " Error: no signatures found. Only images signed by y are booted (INV-02)"),
):
    times = re.search(marker + r" (\d)", task)
    if times and starts <= int(times[1]):
        # A toolchain's failure has its own status, the box image's another.
        status, code = (("toolchain_rejected", 11) if error.startswith("toolchain ")
                        else ("image_rejected", 9))
        record("run_finished", status=status, exit_code=code, error=error, duration_ms=1,
               denials={"dns": 0, "tcp": 0, "secret_violation": 0})
        print(json.dumps({"schema_version": 1, "run_id": run_id, "status": status,
                          "exit_code": code, "events_file": events, "patch_file": None,
                          "error": error}))
        sys.exit(code)
if "sleep" in task:
    with open(group, "w") as out:
        out.write(str(os.getpgid(0)))
    # The box: a process of its own, in microbox's group.
    subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL)
    time.sleep(60)
if "fail" in task:
    record("run_finished", status="agent_failed", exit_code=7,
           error="the agent exited with code 3", duration_ms=5,
           denials={"dns": 0, "tcp": 0, "secret_violation": 0})
    print(json.dumps({"schema_version": 1, "run_id": run_id, "status": "agent_failed",
                      "exit_code": 7, "events_file": events, "patch_file": None,
                      "error": "the agent exited with code 3"}))
    sys.exit(7)
record("denial", kind="dns", destination="forbidden.example",
       observed_at="2026-12-20T12:00:00.000001Z")
record("run_finished", status="succeeded", exit_code=0, duration_ms=5,
       denials={"dns": 1, "tcp": 0, "secret_violation": 0})
patch = os.path.join(events_dir, run_id + ".patch")
with open(patch, "w") as out:
    out.write("diff --git a/x b/x\nnew file mode 100644\nindex 0000000..e69de29\n")
    if "change the policy" in task:
        subprocess.run(["git", "rm", "--quiet", ".microbox.toml"], check=True)
        out.flush()
        subprocess.run(["git", "diff", "--cached", "--binary", base], stdout=out, check=True)
print(json.dumps({"schema_version": 1, "run_id": run_id, "status": "succeeded",
                  "exit_code": 0, "events_file": events, "patch_file": patch, "error": None}))
"""


#: The UID the runner is told it runs as: the pod's (the tests may run as root).
RUNNER_UID = 10001


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed git arguments
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def forwarder() -> Generator[tuple[str, int]]:
    """Something listening where the forwarder would."""
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                server.accept()[0].close()
            except TimeoutError:
                continue
            except OSError:
                return

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield ("127.0.0.1", int(server.getsockname()[1]))
    stop.set()
    thread.join()
    server.close()


@pytest.fixture
def bundle(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "workspace"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", "README.md")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    commit = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/amp/base", commit)
    bundle = tmp_path / "workspace.bundle"
    git(repo, "bundle", "create", "--quiet", str(bundle), "refs/amp/base")
    return bundle, commit


@pytest.fixture
def microbox(tmp_path: Path) -> Path:
    script = tmp_path / "bin" / "microbox"
    script.parent.mkdir()
    script.write_text(f"#!{sys.executable}\n{FAKE_MICROBOX}")
    script.chmod(0o755)
    return script


def make_runner(
    tmp_path: Path,
    bundle: tuple[Path, str],
    microbox: Path,
    forwarder: tuple[str, int],
    *,
    task: str = "true",
    agent_uid: int = 1000,
    wall_clock_limit_ms: int = 30_000,
) -> Runner:
    file, commit = bundle
    run = RunInput(
        run_id="contract-run",
        base_commit=commit,
        task=task,
        microbox_image="microbox-base",
        profiles=("amp-forwarder",),
        agent_uid=agent_uid,
        wall_clock_limit_ms=wall_clock_limit_ms,
        max_limits={"vcpus": 8, "memory_mib": 8192, "disk_mib": 17408},
    )
    return Runner(
        run,
        bundle=file,
        work_dir=tmp_path / "work",
        msb_dir=tmp_path / "no-msb",
        microbox=str(microbox),
        forwarder=forwarder,
        forwarder_ca=tmp_path / "no-ca.pem",
        forwarder_wait_s=2,
        uid=RUNNER_UID,
    )


def summary_of(document: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], document["summary"])


def calls(tmp_path: Path) -> list[list[str]]:
    log = tmp_path / "work" / "microbox-calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_microbox_never_runs_under_the_guest_agent_uid(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder, agent_uid=RUNNER_UID)

    document = runner.execute().document()

    assert calls(tmp_path) == [], "microbox ran although its UID is the agent's"
    summary = summary_of(document)
    assert summary["status"] == "internal_error"
    assert "the guest agent's UID" in str(summary["error"])
    assert document["patch"] == ""


def test_the_runner_runs_microbox_with_the_run_and_relabels_its_events(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder, task="echo hi > x")

    document = runner.execute().document()

    [call] = calls(tmp_path)
    _, commit = bundle
    assert call[0] == "run"
    assert call[call.index("--base") + 1] == commit
    assert call[call.index("--image") + 1] == "microbox-base"
    assert call[call.index("--profile") + 1] == "amp-forwarder"
    assert "--json" in call
    # microbox runs in a checkout of the base commit.
    assert git(tmp_path / "work" / "repo", "rev-parse", "HEAD").strip() == commit
    events = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert [e["type"] for e in events] == ["run_started", "denial", "run_finished"]
    assert {e["run_id"] for e in events} == {"contract-run"}
    assert {e["microbox_run_id"] for e in events} == {"20261220T120000Z-00000000000000aa"}
    # The commit of the checkout the box got, for the run's factory state.
    assert events[0]["start_commit"] == commit
    summary = summary_of(document)
    assert (summary["status"], summary["exit_code"], summary["run_id"]) == (
        "succeeded",
        0,
        "contract-run",
    )
    assert document["patch"] != ""
    assert cast(dict[str, object], document["runner"])["uid"] == RUNNER_UID


# --- the repository config -----------------------------------------------------------------


@pytest.fixture
def configured(tmp_path: Path) -> Callable[..., tuple[Path, str]]:
    """The bundle of a repository's start commit with these files, and that commit."""

    def make(**files: str) -> tuple[Path, str]:
        repo = tmp_path / "configured"
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        (repo / "README.md").write_text("hello\n")
        for name, content in files.items():
            (repo / f".{name}.toml").write_text(content)
        commit = commit_all(repo, "configured")
        # What is there now is not what the run starts from.
        (repo / ".amp.toml").write_text("not = [toml")
        file = tmp_path / "configured.bundle"
        bundle_start_commit(repo / ".git" / "objects", commit, file)
        return file, commit

    return make


Configured = Callable[..., tuple[Path, str]]


def test_microbox_gets_the_toolchains_the_start_commit_names(
    tmp_path: Path, configured: Configured, microbox: Path, forwarder: tuple[str, int]
) -> None:
    bundle = configured(amp='[toolchains]\npython = "3.13.18"\nrust = "1.97.0"\n')

    make_runner(tmp_path, bundle, microbox, forwarder).execute()

    [call] = calls(tmp_path)
    named = [call[i + 1] for i, argument in enumerate(call) if argument == "--toolchain"]
    assert named == ["python@3.13.18", "rust@1.97.0"]
    # Nothing but limits needs another commit than the start commit.
    assert call[call.index("--base") + 1] == bundle[1]


def test_microboxs_refusal_of_a_version_is_the_runs(
    tmp_path: Path, configured: Configured, microbox: Path, forwarder: tuple[str, int]
) -> None:
    bundle = configured(amp='[toolchains]\npython = "3.13.1"\n')

    summary = summary_of(make_runner(tmp_path, bundle, microbox, forwarder).execute().document())

    assert (summary["status"], summary["exit_code"]) == ("toolchain_rejected", 11)
    assert "available: python@3.13.18" in str(summary["error"])


@pytest.mark.parametrize("failure", ["save-hangs", "save-breaks", "verify-hangs"])
def test_a_box_that_did_not_get_what_it_needs_to_start_is_started_again(
    tmp_path: Path,
    bundle: tuple[Path, str],
    microbox: Path,
    forwarder: tuple[str, int],
    failure: str,
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder, task=f"true # {failure} 2")

    document = runner.execute().document()

    assert summary_of(document)["status"] == "succeeded"
    assert len(calls(tmp_path)) == 3
    # Only the box that ran is in the run's events and patch.
    events = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert [event["type"] for event in events] == ["run_started", "denial", "run_finished"]
    assert document["patch"]


@pytest.mark.parametrize(
    ("task", "starts", "status"),
    [
        ("true # save-hangs 9", 3, ("toolchain_rejected", 11)),
        ("true # unsigned 9", 1, ("image_rejected", 9)),
    ],
)
def test_a_box_is_started_again_twice_at_most_and_never_after_a_refused_signature(
    tmp_path: Path,
    bundle: tuple[Path, str],
    microbox: Path,
    forwarder: tuple[str, int],
    task: str,
    starts: int,
    status: tuple[str, int],
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder, task=task)

    summary = summary_of(runner.execute().document())

    assert (summary["status"], summary["exit_code"]) == status
    assert len(calls(tmp_path)) == starts


@pytest.mark.parametrize(
    ("files", "said"),
    [
        ({"amp": "packages = 1\n"}, "`packages` is reserved"),
        (
            {"amp": '[limits]\nmemory_mib = { value = 8193, reason = "r" }\n'},
            "at most 8192",
        ),
        (
            {"amp": "[limits]\nvcpus = 1\n", "microbox": "[limits]\nvcpus = 1\n"},
            ".microbox.toml sets limits",
        ),
        ({"amp": "[limits]\nvcpus = 1\n", "microbox": "[limits\n"}, ".microbox.toml"),
        # More digits than Python turns into an integer.
        ({"amp": f"[limits]\nvcpus = {'9' * 5000}\n"}, ".amp.toml"),
        ({"amp": "[limits]\nvcpus = 1\n", "microbox": f"x = {'9' * 5000}\n"}, ".microbox.toml"),
    ],
)
def test_a_refused_config_ends_the_run_before_microbox(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    files: dict[str, str],
    said: str,
) -> None:
    document = make_runner(tmp_path, configured(**files), microbox, forwarder).execute().document()

    assert calls(tmp_path) == []
    summary = summary_of(document)
    assert (summary["status"], summary["exit_code"]) == ("policy_rejected", 4)
    assert said in str(summary["error"])
    [finished] = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert finished["recorded_by"] == RECORDED_BY


HOOK = '{ command = ["/bin/true"] }'
HOST = '{ host = "example.com", reason = "wanted" }'


@pytest.mark.parametrize(
    ("policy", "key"),
    [
        (f"[hooks]\npre_start = [{HOOK}]\n", "hooks"),
        (f"[hooks]\non_violation = [{HOOK}]\n", "hooks"),
        (f"[egress]\nallow = [{HOST}]\n", "egress.allow"),
        # The other ways to a host: a profile that opens some, and a secret bound to one.
        ('profiles = ["llm-anthropic"]\n', "profiles"),
        ('[secrets.TOKEN]\nsource = "env"\nhosts = ["example.com"]\n', "secrets"),
        # What it holds does not matter, nor what stands next to it.
        ("[hooks]\n", "hooks"),
        ("[egress]\nallow = []\n", "egress.allow"),
        ('[egress]\nexclude = ["example.com"]\n', "egress.exclude"),
        (f"[limits]\nvcpus = 1\n[hooks]\npre_start = [{HOOK}]\n", "hooks"),
        # A key that a later microbox may know.
        ("mounts = []\n", "mounts"),
        # The same keys, spelled in the other ways that TOML has.
        (f"hooks.pre_start = [{HOOK}]\n", "hooks"),
        ('[[hooks.pre_start]]\ncommand = ["/bin/true"]\n', "hooks"),
        (f'"hoo\\u006bs" = {{ pre_start = [{HOOK}] }}\n', "hooks"),
        (f"[ 'egress' ]\r\n\"allow\" = [{HOST}]\r\n", "egress.allow"),
        ('[[egress.allow]]\nhost = "example.com"\nreason = "wanted"\n', "egress.allow"),
        ("egress = 1\n", "egress"),
    ],
)
@pytest.mark.parametrize("amp", [None, "[limits]\nvcpus = 1\n"], ids=["alone", "with-limits"])
def test_a_repository_that_has_a_say_in_its_isolation_does_not_run(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    policy: str,
    key: str,
    amp: str | None,
) -> None:
    bundle = configured(microbox=policy, **({"amp": amp} if amp else {}))

    document = make_runner(tmp_path, bundle, microbox, forwarder).execute().document()

    assert calls(tmp_path) == []
    summary = summary_of(document)
    assert (summary["status"], summary["exit_code"]) == ("policy_rejected", 4)
    said = str(summary["error"])
    assert said.startswith(f".microbox.toml: `{key}` is refused: ")
    assert "no say in its own isolation" in said
    [finished] = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert finished["recorded_by"] == RECORDED_BY


@pytest.mark.parametrize(
    "policy",
    [
        # microbox (its crate toml 1.2.3, TOML 1.1) reads `hooks` in the first four. Python's
        # parser reads none of them, and so AMP must not take them for a file without hooks.
        "\ufeff[hooks]\n",
        "limits = {\n  vcpus = 1\n}\n[hooks]\n",
        'toolchains = { a = { version = "1", reason = "\\e" } }\n[hooks]\n',
        'toolchains = { a = { version = "1", reason = "\\x41" }, }\n[hooks]\n',
        "# a comment\r[hooks]\n",
        "[limits]\n[limits]\n",
        "[hooks",
        f"x = {'9' * 5000}\n",
        f"x = {'[' * 5000}\n",
    ],
    ids=["bom", "lines", "escape", "hex", "return", "twice", "torn", "number", "depth"],
)
def test_a_microbox_policy_that_amp_cannot_read_is_not_taken_for_a_harmless_one(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    policy: str,
) -> None:
    runner = make_runner(tmp_path, configured(microbox=policy), microbox, forwarder)

    summary = summary_of(runner.execute().document())

    assert calls(tmp_path) == []
    assert (summary["status"], summary["exit_code"]) == ("policy_rejected", 4)
    assert str(summary["error"]).startswith(".microbox.toml: not TOML")


def test_a_microbox_policy_of_limits_and_toolchains_is_left_to_microbox(
    tmp_path: Path, configured: Configured, microbox: Path, forwarder: tuple[str, int]
) -> None:
    policy = '[limits]\nidle = "2m"\n[toolchains.node]\nversion = "22.24.0"\nreason = "r"\n'
    bundle = configured(microbox=policy)

    document = make_runner(tmp_path, bundle, microbox, forwarder).execute().document()

    assert summary_of(document)["status"] == "succeeded"
    [call] = calls(tmp_path)
    assert call[call.index("--base") + 1] == bundle[1]


@pytest.mark.parametrize(
    "existing", [None, '[toolchains.node]\nversion = "22.24.0"\nreason = "tests"\n']
)
def test_limits_reach_microbox_as_its_project_policy_and_the_patch_fits_the_start_commit(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    existing: str | None,
) -> None:
    reason = 'the "linker"\\ needs it\x7f é'
    amp = f"[limits]\nvcpus = 1\nmemory_mib = {{ value = 8192, reason = {json.dumps(reason)} }}\n"
    files = {"amp": amp.replace("\x7f", "\\u007f")}
    file, commit = configured(**files, **({"microbox": existing} if existing else {}))

    document = make_runner(tmp_path, (file, commit), microbox, forwarder).execute().document()

    [call] = calls(tmp_path)
    base = call[call.index("--base") + 1]
    repo = tmp_path / "work" / "repo"
    assert base != commit
    assert git(repo, "diff", "--name-only", commit, base).split() == [".microbox.toml"]
    policy = tomllib.loads(git(repo, "show", f"{base}:.microbox.toml"))
    assert policy.pop("limits") == {"vcpus": 1, "memory_mib": {"value": 8192, "reason": reason}}
    assert policy == (tomllib.loads(existing) if existing else {})
    # The run is on record with the commit it started from.
    started = json.loads(str(document["events"]).splitlines()[0])
    assert started["policy"]["project_policy"] == {"commit": commit, "microbox_commit": base}
    assert summary_of(document)["status"] == "succeeded"
    assert document["patch"] != ""


HOUR = {"value": "3600s", "reason": "the run's time limit, set when it was started"}
TOOLCHAIN = '[toolchains.node]\nversion = "22.24.0"\nreason = "tests"\n'


@pytest.mark.parametrize(
    ("files", "limits"),
    [
        pytest.param({}, {"wall_clock": HOUR}, id="no-policy"),
        pytest.param({"microbox": TOOLCHAIN}, {"wall_clock": HOUR}, id="no-limits"),
        pytest.param(
            {"microbox": f'[limits]\nidle = "2m"\n{TOOLCHAIN}'},
            {"idle": "2m", "wall_clock": HOUR},
            id="limits-of-the-policy",
        ),
        pytest.param(
            {"amp": "[limits]\nvcpus = 1\n"}, {"vcpus": 1, "wall_clock": HOUR}, id="with-limits"
        ),
    ],
)
def test_microbox_lets_the_agent_work_for_as_long_as_a_longer_time_limit_says(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    files: dict[str, str],
    limits: dict[str, object],
) -> None:
    """By itself it ends an agent after 30 minutes."""
    bundle = configured(**files)
    runner = make_runner(tmp_path, bundle, microbox, forwarder, wall_clock_limit_ms=3_600_000)

    document = runner.execute().document()

    assert summary_of(document)["status"] == "succeeded", summary_of(document)
    [call] = calls(tmp_path)
    base = call[call.index("--base") + 1]
    policy = tomllib.loads(git(tmp_path / "work" / "repo", "show", f"{base}:.microbox.toml"))
    assert policy.pop("limits") == limits
    assert policy == (tomllib.loads(TOOLCHAIN) if "microbox" in files else {})


@pytest.mark.parametrize(
    ("limit_ms", "files"),
    [
        pytest.param(1_800_000, {}, id="microboxs-own-is-enough"),
        # Both limits hold, and the shorter one ends the run.
        pytest.param(3_600_000, {"microbox": '[limits]\nwall_clock = "10m"\n'}, id="the-policys"),
    ],
)
def test_microbox_starts_from_the_start_commit_when_its_time_needs_no_change(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    limit_ms: int,
    files: dict[str, str],
) -> None:
    bundle = configured(**files)

    make_runner(tmp_path, bundle, microbox, forwarder, wall_clock_limit_ms=limit_ms).execute()

    [call] = calls(tmp_path)
    assert call[call.index("--base") + 1] == bundle[1]


@pytest.mark.parametrize(
    ("policy", "said"),
    [
        pytest.param(
            'limits = { idle = "2m" }\n', "write its limits as a [limits] table", id="inline"
        ),
        pytest.param('[limits]\nidle = "2m"\n[hooks]\n', "`hooks` is refused", id="hooks"),
        # Its own wall clock needs no line of AMP's; the file is refused all the same.
        pytest.param(
            '[limits]\nwall_clock = "10m"\n[egress]\nallow = []\n',
            "`egress.allow` is refused",
            id="hosts",
        ),
        pytest.param("[limits\n", "not TOML", id="malformed"),
    ],
)
def test_a_longer_time_with_a_policy_that_is_refused_ends_the_run_before_microbox(
    tmp_path: Path,
    configured: Configured,
    microbox: Path,
    forwarder: tuple[str, int],
    policy: str,
    said: str,
) -> None:
    bundle = configured(microbox=policy)
    runner = make_runner(tmp_path, bundle, microbox, forwarder, wall_clock_limit_ms=3_600_000)

    summary = summary_of(runner.execute().document())

    assert calls(tmp_path) == []
    assert (summary["status"], summary["exit_code"]) == ("policy_rejected", 4)
    assert str(summary["error"]).startswith(".microbox.toml: ")
    assert said in str(summary["error"])


def test_a_patch_of_the_policy_amp_added_is_rejected(
    tmp_path: Path, configured: Configured, microbox: Path, forwarder: tuple[str, int]
) -> None:
    bundle = configured(amp="[limits]\nvcpus = 1\n")
    runner = make_runner(tmp_path, bundle, microbox, forwarder, task="change the policy")

    document = runner.execute().document()

    summary = summary_of(document)
    assert (summary["status"], summary["exit_code"]) == ("patch_rejected", 6)
    assert ".microbox.toml" in str(summary["error"])
    assert document["patch"] == ""
    events = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert [e["type"] for e in events].count("run_finished") == 1


def test_a_failed_agent_keeps_no_patch(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder, task="fail")

    document = runner.execute().document()

    summary = summary_of(document)
    assert (summary["status"], summary["exit_code"]) == ("agent_failed", 7)
    assert document["patch"] == ""


def test_the_wall_clock_limit_stops_the_box_and_is_recorded(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    # Long enough for the box to start on a busy machine: with 1 s the limit could pass before it.
    runner = make_runner(
        tmp_path, bundle, microbox, forwarder, task="sleep", wall_clock_limit_ms=5000
    )
    started = time.monotonic()

    document = runner.execute().document()

    assert time.monotonic() - started < 15
    assert [call[:2] for call in calls(tmp_path)] == [["run", "--task"], ["stop", "--all"]]
    events = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert [e["type"] for e in events] == ["run_started", "limit_reached", "run_finished"]
    limit, finished = events[1], events[2]
    assert (limit["limit"], limit["limit_ms"], limit["recorded_by"]) == (
        "wall_clock",
        5000,
        RECORDED_BY,
    )
    assert (finished["status"], finished["exit_code"]) == ("limit_reached", 5)
    assert {e["run_id"] for e in events} == {"contract-run"}
    assert document["patch"] == ""


@pytest.fixture
def first_process() -> Generator[None]:
    """This process gets the orphans below it, as the first process of the run pod does. An ended
    one is there until it asks for it."""
    prctl, set_child_subreaper = ctypes.CDLL(None, use_errno=True).prctl, 36
    assert prctl(set_child_subreaper, 1, 0, 0, 0) == 0
    yield
    assert prctl(set_child_subreaper, 0, 0, 0, 0) == 0


@pytest.mark.usefixtures("first_process")
def test_the_box_is_destroyed_only_once_its_killed_process_is_gone(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(
        tmp_path, bundle, microbox, forwarder, task="sleep", wall_clock_limit_ms=5000
    )

    summary = summary_of(runner.execute().document())

    assert summary["status"] == "limit_reached", summary


def test_a_killed_box_that_does_not_go_is_waited_for_only_so_long(
    tmp_path: Path,
    bundle: tuple[Path, str],
    microbox: Path,
    forwarder: tuple[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("amp_sandbox.microvm_runner._GONE_TIMEOUT_S", 0.5)
    asked: list[int] = []

    def still_there(group: int, number: int) -> None:
        if number == 0:
            asked.append(group)
        else:
            os.kill(-group, number)

    monkeypatch.setattr("amp_sandbox.microvm_runner.os.killpg", still_there)
    runner = make_runner(
        tmp_path, bundle, microbox, forwarder, task="sleep", wall_clock_limit_ms=5000
    )
    started = time.monotonic()

    summary = summary_of(runner.execute().document())

    assert asked
    assert time.monotonic() - started < 15
    # The box is destroyed all the same. Whether that works in time depends on the machine.
    assert [call[:2] for call in calls(tmp_path)] == [["run", "--task"], ["stop", "--all"]]
    assert summary["status"] in ("limit_reached", "internal_error"), summary
    assert "wall-clock limit of 5000 ms" in str(summary["error"])


def test_a_box_that_cannot_be_destroyed_is_an_error_that_says_why(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(
        tmp_path, bundle, microbox, forwarder, task="sleep", wall_clock_limit_ms=5000
    )
    (tmp_path / "work").mkdir(exist_ok=True)
    (tmp_path / "work" / "box-group-stays").touch()

    summary = summary_of(runner.execute().document())

    error = str(summary["error"])
    assert summary["status"] == "internal_error"
    assert "microbox stop --all exited 1: a line on stderr" in error
    assert error.isprintable()
    assert len(error) < 1000


def test_a_run_that_is_stopped_ends_its_box_and_keeps_its_events(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder, task="sleep")
    # The backend puts it next to the workspace. Late enough for the box to have started on a
    # busy machine.
    threading.Timer(5, (bundle[0].parent / "stop").touch).start()
    started = time.monotonic()

    document = runner.execute().document()

    assert time.monotonic() - started < 15
    assert [call[:2] for call in calls(tmp_path)] == [["run", "--task"], ["stop", "--all"]]
    events = [json.loads(line) for line in str(document["events"]).splitlines()]
    assert [e["type"] for e in events] == ["run_started", "run_finished"]
    assert (events[1]["status"], events[1]["exit_code"]) == ("internal_error", 1)
    assert events[1]["error"] == STOPPED_MESSAGE
    # For the run's factory state.
    assert events[0]["start_commit"] == bundle[1]
    assert document["patch"] == ""


def test_a_run_that_is_stopped_before_its_box_starts_none(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder)
    (bundle[0].parent / "stop").touch()

    summary = summary_of(runner.execute().document())

    assert calls(tmp_path) == []
    assert summary["status"] == "internal_error"
    assert "stopped" in str(summary["error"])


def test_without_the_forwarder_the_run_does_not_start(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = ("127.0.0.1", int(probe.getsockname()[1]))
    runner = make_runner(tmp_path, bundle, microbox, closed)

    document = runner.execute().document()

    assert calls(tmp_path) == []
    summary = summary_of(document)
    assert summary["status"] == "internal_error"
    assert "forwarder" in str(summary["error"])


def test_a_missing_base_commit_ends_the_run_before_microbox(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    file, _ = bundle
    runner = make_runner(tmp_path, (file, "0" * 40), microbox, forwarder)

    summary = summary_of(runner.execute().document())

    assert summary["status"] == "internal_error"
    assert calls(tmp_path) == []


def test_a_workspace_that_unpacks_beyond_the_limit_ends_the_run_before_microbox(
    tmp_path: Path, microbox: Path, forwarder: tuple[str, int]
) -> None:
    repo = tmp_path / "large"
    make_repeating_repository(repo)
    commit = git(repo, "rev-parse", "HEAD").strip()
    file = tmp_path / "workspace.bundle"
    bundle_start_commit(repo / ".git" / "objects", commit, file)
    assert file.stat().st_size < 100_000
    runner = make_runner(tmp_path, (file, commit), microbox, forwarder)

    summary = summary_of(runner.execute().document())

    assert summary["status"] == "internal_error"
    assert "unpacks to more than" in str(summary["error"])
    assert calls(tmp_path) == []


def test_the_agent_gets_the_dummy_key_and_the_forwarder_and_the_task_unchanged(
    tmp_path: Path,
) -> None:
    task = "printf '%s %s ' \"$ANTHROPIC_API_KEY\" \"$ANTHROPIC_BASE_URL\"; echo 'it''s'"

    done = subprocess.run(  # noqa: S603 - the command the runner gives microbox
        ["/bin/sh", "-c", agent_command(task)],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": os.environ["PATH"]},
    )

    assert done.stdout == f"{MODEL_KEY} {MODEL_BASE_URL} its\n"


def test_only_the_task_is_started_with_the_task_s_shell() -> None:
    """The run log takes what is started like this for the task."""
    assert agent_command("ls").count("/bin/sh") == 1


def test_the_agent_gets_the_one_model_of_its_definition(tmp_path: Path) -> None:
    command = agent_command("env", model="claude-haiku-5-5")

    done = subprocess.run(  # noqa: S603 - the command the runner gives microbox
        ["/bin/sh", "-c", command],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": os.environ["PATH"]},
    )

    models = [line.split("=", 1) for line in done.stdout.splitlines() if "MODEL" in line]
    # Whatever name Claude Code asks for a model by, it is this one.
    assert {name for name, _ in models} >= {
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_FABLE_MODEL",
    }
    assert {model for _, model in models} == {"claude-haiku-5-5"}
    assert "MODEL=" not in agent_command("env")


def in_the_box(command: str, *, seconds: float = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the command the runner gives microbox
        ["/bin/sh", "-c", command],
        capture_output=True,
        text=True,
        timeout=seconds,
        check=False,
        env={"PATH": os.environ["PATH"]},
    )


@pytest.mark.parametrize("exit_code", [0, 3])
def test_the_command_ends_with_the_task_and_as_it_did(exit_code: int) -> None:
    started = time.monotonic()
    done = in_the_box(agent_command(f"exit {exit_code}", every_s=30))

    assert (done.returncode, done.stdout, done.stderr) == (exit_code, "", "")
    assert time.monotonic() - started < 10, "it waited for what runs next to the task"


def test_an_agent_that_works_without_output_counts_as_active() -> None:
    quiet = "end=$(($(date +%s) + 2)); while [ $(date +%s) -lt $end ]; do :; done"

    assert set(in_the_box(agent_command(quiet, every_s=0.2)).stdout) == {"."}


def test_only_a_process_that_does_something_counts_as_activity(tmp_path: Path) -> None:
    """Against a /proc of this test's own, because this machine's is never quiet."""

    def process(pid: int, user_ticks: int) -> None:
        (tmp_path / str(pid)).mkdir(exist_ok=True)
        fields = f"S 1 {pid} {pid} 0 -1 4194304 88 0 0 0 {user_ticks} 7 0 0 20 0 1 0 100"
        (tmp_path / str(pid) / "stat").write_text(f"{pid} (a) *) {fields}\n")

    process(11, 5)
    process(12, 5)
    stuck = in_the_box(agent_command("sleep 1", every_s=0.1, proc=str(tmp_path)))
    (tmp_path / "12" / "next").write_text(
        (tmp_path / "12" / "stat").read_text().replace("5 7", "6 7")
    )
    works = in_the_box(
        agent_command(
            f"sleep 0.5; mv {tmp_path}/12/next {tmp_path}/12/stat; sleep 0.5",
            every_s=0.1,
            proc=str(tmp_path),
        )
    )
    ended = in_the_box(
        agent_command(
            f"sleep 0.5; mv {tmp_path}/12 {tmp_path}/gone; sleep 0.5",
            every_s=0.1,
            proc=str(tmp_path),
        )
    )

    assert (stuck.stdout, stuck.stderr) == ("", "")
    assert (works.stdout, works.stderr) == (".", "")
    assert (ended.stdout, ended.stderr) == (".", "")


def test_relabel_keeps_microbox_id_and_drops_what_is_not_a_record() -> None:
    raw = b'{"schema_version":1,"run_id":"m-1","type":"run_started"}\nnot json\n[1]\n\n'

    assert relabel(raw, "amp-1") == [
        {"schema_version": 1, "run_id": "amp-1", "type": "run_started", "microbox_run_id": "m-1"}
    ]


def test_relabel_keeps_a_record_whose_path_holds_a_unicode_line_separator() -> None:
    path = ".github/workflows/a\u2028b\u2029c\u0085d.yml"
    record = {
        "run_id": "m-1",
        "type": "patch_rejected",
        "violations": [{"reason": "workflow", "path": path}],
    }
    raw = json.dumps(record, ensure_ascii=False).encode() + b"\n"

    assert relabel(raw, "amp-1") == [{**record, "run_id": "amp-1", "microbox_run_id": "m-1"}]


def test_the_result_line_survives_other_log_lines() -> None:
    document: dict[str, object] = {"result_version": 1, "summary": {"status": "succeeded"}}
    log = f"msb: starting\n{result_line(document)}\nforwarder stopped\n"

    assert parse_result(log) == document
    assert parse_result("no result here\n") is None


def test_the_gate_waits_for_the_policy_and_fails_if_it_never_comes() -> None:
    listening = socket.create_server(("127.0.0.1", 0))
    reachable = f"127.0.0.1:{listening.getsockname()[1]}"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        blocked = f"127.0.0.1:{probe.getsockname()[1]}"
    try:
        assert not wait_for_policy(reachable, timeout_s=1.5, interval_s=0.1)
        assert wait_for_policy(blocked, timeout_s=5, interval_s=0.1)
    finally:
        listening.close()


def test_microbox_never_runs_as_root(
    tmp_path: Path, bundle: tuple[Path, str], microbox: Path, forwarder: tuple[str, int]
) -> None:
    runner = make_runner(tmp_path, bundle, microbox, forwarder)
    runner.uid = 0

    summary = runner.execute().document()["summary"]

    assert calls(tmp_path) == []
    assert isinstance(summary, dict)
    assert summary["status"] == "internal_error"


def test_the_runner_reports_its_seccomp_mode_and_apparmor_label(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    (proc / "attr").mkdir(parents=True)
    (proc / "status").write_text("Name:\tpython\nSeccomp:\t2\nSeccomp_filters:\t1\n")
    (proc / "attr" / "current").write_text("cri-containerd.apparmor.d (enforce)\n")

    assert confinement(proc) == {
        "seccomp": "2",
        "apparmor": "cri-containerd.apparmor.d (enforce)",
    }


def make_certificates(directory: Path, prefix: str) -> None:
    """A CA and a certificate for the host-service name, as ./setup makes them."""

    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True)  # noqa: S603, S607

    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
    openssl("req", "-x509", *ec, "-keyout", f"{prefix}ca.key", "-out", f"{prefix}ca.pem",
            "-days", "1", "-subj", "/CN=test CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign")  # fmt: skip
    openssl("req", *ec, "-keyout", f"{prefix}tls.key", "-out", f"{prefix}tls.csr",
            "-subj", "/CN=host.microsandbox.internal")  # fmt: skip
    (directory / f"{prefix}tls.ext").write_text(
        "subjectAltName=DNS:host.microsandbox.internal\nbasicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n"
    )
    openssl("x509", "-req", "-in", f"{prefix}tls.csr", "-CA", f"{prefix}ca.pem",
            "-CAkey", f"{prefix}ca.key", "-CAcreateserial", "-days", "1",
            "-extfile", f"{prefix}tls.ext", "-out", f"{prefix}tls.crt")  # fmt: skip


@pytest.fixture
def tls_forwarder(tmp_path: Path) -> Generator[tuple[tuple[str, int], Path, list[str]]]:
    """A TLS server with the forwarder's kind of certificate; records each handshake's ALPN."""
    certificates = tmp_path / "certificates"
    certificates.mkdir()
    make_certificates(certificates, "")
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(certificates / "tls.crt", certificates / "tls.key")
    context.set_alpn_protocols(["http/1.1"])
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.2)
    negotiated: list[str] = []
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                with context.wrap_socket(connection, server_side=True) as tls:
                    negotiated.append(str(tls.selected_alpn_protocol()))
            except OSError:
                negotiated.append("handshake failed")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield ("127.0.0.1", int(server.getsockname()[1])), certificates, negotiated
    stop.set()
    thread.join()
    server.close()


def test_the_runner_checks_the_forwarder_with_a_tls_handshake_against_its_ca(
    tmp_path: Path,
    bundle: tuple[Path, str],
    microbox: Path,
    tls_forwarder: tuple[tuple[str, int], Path, list[str]],
) -> None:
    address, certificates, negotiated = tls_forwarder
    runner = make_runner(tmp_path, bundle, microbox, address)
    runner.forwarder_ca = certificates / "ca.pem"

    summary = summary_of(runner.execute().document())

    assert summary["status"] == "succeeded"
    assert negotiated == ["http/1.1"], "the probe was not one clean TLS handshake"


def test_a_forwarder_certificate_from_another_ca_stops_the_run(
    tmp_path: Path,
    bundle: tuple[Path, str],
    microbox: Path,
    tls_forwarder: tuple[tuple[str, int], Path, list[str]],
) -> None:
    address, certificates, _ = tls_forwarder
    make_certificates(certificates, "other-")
    runner = make_runner(tmp_path, bundle, microbox, address)
    runner.forwarder_ca = certificates / "other-ca.pem"

    summary = summary_of(runner.execute().document())

    assert calls(tmp_path) == []
    assert summary["status"] == "internal_error"
    assert "certificate" in str(summary["error"]).lower()
