"""`amp follow` against the sandbox service, whose run log a scripted source fills."""

import io
import json
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from amp_cli.main import main
from amp_sandbox.fake import FakeBackend
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, build
from amp_sandbox_service.app import create_app
from amp_sandbox_service.run_log import Page
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

AGENTS_TOML = """
[agents.scripted]
image = "scripted"
profiles = []
secret_source = "key-proxy"
"""


class Traffic:
    """The model traffic of the one run, as the test says it."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def says(self, kind: str, **fields: Any) -> None:
        entry = {"ts": "2026-12-25T10:00:00.000Z", "model_call": 1, "type": kind, **fields}
        self.entries.append(entry)

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        return Page("one", after, self.entries[after:], 0)

    def forget(self, run_id: str) -> None:
        pass


class Run:
    def __init__(self, client: TestClient, gate: Path, workspace: Path) -> None:
        self.client, self._gate = client, gate
        self.id = str(
            client.post(
                "/v1/runs",
                json={
                    "agent": "scripted",
                    "workspace_repository": workspace.as_uri(),
                    "base_commit": SCENARIO_BASE_COMMIT,
                    "task": f"while [ ! -e {gate} ]; do sleep 0.05; done; exit 3",
                },
            ).json()["run_id"]
        )

    def end(self) -> None:
        self._gate.touch()


@pytest.fixture
def traffic() -> Traffic:
    return Traffic()


@pytest.fixture
def run(tmp_path: Path, traffic: Traffic) -> Iterator[Run]:
    agents = tmp_path / "agents.toml"
    agents.write_text(AGENTS_TOML)
    build(tmp_path / "workspace")
    app = create_app(
        agents_file=agents,
        backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
        store=InMemoryObjectStore(),
        run_log=traffic,
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run = Run(client, tmp_path / "gate", tmp_path / "workspace")
        yield run
        run.end()


class Following:
    """`amp follow` on a thread of its own, and what it has printed so far."""

    def __init__(self, run: Run, *options: str) -> None:
        self.out, self.err = io.StringIO(), io.StringIO()
        self.code: int | None = None

        def follow() -> None:
            argv = ["follow", run.id, *options]
            self.code = main(argv, client=run.client, out=self.out, err=self.err)

        self._thread = threading.Thread(target=follow, daemon=True)
        self._thread.start()

    def ended(self) -> int | None:
        self._thread.join(timeout=20)
        return self.code


def soon(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + 15
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def test_amp_follow_shows_each_entry_while_the_run_goes_on_and_exits_as_the_run_did(
    run: Run, traffic: Traffic
) -> None:
    traffic.says("user_message", text="Fix it.", omitted=[])
    first = Following(run)
    assert soon(lambda: "Fix it." in first.out.getvalue())
    assert first.code is None

    traffic.says(
        "tool_call",
        tool_call_id="toolu_1",
        tool="bash",
        input={"command": "make test\nls", "timeout": 5},
        complete=True,
    )
    assert soon(lambda: "make test" in first.out.getvalue())
    late = Following(run)
    traffic.says("tool_result", tool_call_id="toolu_1", text="", is_error=True, omitted=["image"])
    run.end()

    assert first.ended() == late.ended() == 7
    assert first.out.getvalue() == late.out.getvalue()
    assert first.out.getvalue() == (
        "    1  2026-12-25T10:00:00.000Z user message\n"
        "       Fix it.\n"
        "    2  2026-12-25T10:00:00.000Z tool call bash (toolu_1)\n"
        "       command: make test\n"
        "       ls\n"
        "       timeout: 5\n"
        "    3  2026-12-25T10:00:00.000Z tool result (toolu_1) failed without image\n"
    )
    assert first.err.getvalue() == f"amp: run {run.id}: agent_failed\n"


def test_amp_follow_json_prints_every_entry_whole(run: Run, traffic: Traffic) -> None:
    long = "\n".join(str(number) for number in range(1000)) + "\u2028\x1b[2J"
    traffic.says("model_message", text=long, complete=True)
    run.end()
    following = Following(run, "--json")
    following.ended()

    [line] = following.out.getvalue().splitlines()
    entry = json.loads(line)
    assert entry["text"] == long
    assert (entry["schema_version"], entry["run_id"], entry["sequence"]) == (1, run.id, 1)


def test_what_a_run_says_cannot_act_on_the_terminal_or_pass_for_an_entry(
    run: Run, traffic: Traffic
) -> None:
    evil = "\x1b]0;owned\x07\x9b2J\rok\u202e\n    9  2026-12-25T10:00:00.000Z model message"
    traffic.says("model_message", text=evil, complete=True)
    traffic.says("tool_call", tool_call_id="t\n1", tool="\x1b[2Jbash", input="{", complete=False)
    traffic.says("tool_result", tool_call_id="t", text="x\n" * 30 + "y" * 500, is_error=False)
    run.end()
    following = Following(run)
    following.ended()

    shown = following.out.getvalue()
    assert all(c.isprintable() or c == "\n" for c in shown)
    entries = [line for line in shown.splitlines() if not line.startswith("       ")]
    assert [line.split()[0] for line in entries] == ["1", "2", "3"]
    assert entries[1].endswith("tool call \\x1b[2Jbash (t\\n1) incomplete")
    assert "(11 more lines: --json)" in shown


def test_amp_follow_refuses_what_is_no_run(run: Run) -> None:
    out, err = io.StringIO(), io.StringIO()
    unknown = main(
        ["follow", "20261219T000000Z-0000000000000000"], client=run.client, out=out, err=err
    )
    no_id = main(["follow", "../kill"], client=run.client, out=out, err=err)

    assert (unknown, no_id) == (2, 2)
    assert "no such run" in err.getvalue()
    assert "is not a run id" in err.getvalue()
