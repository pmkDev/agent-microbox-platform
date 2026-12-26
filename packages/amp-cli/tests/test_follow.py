"""`amp follow` against the sandbox service, whose run log a scripted source fills."""

import io
import json
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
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
    """The model traffic and the programs of the one run, as the test says them."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self._programs = 0

    def says(self, kind: str, **fields: Any) -> None:
        entry = {"ts": "2026-12-25T10:00:00.000Z", "model_call": 1, "type": kind, **fields}
        self.entries.append(entry)

    def asks(self, call: str, command: str) -> None:
        self.says(
            *("tool_call",), tool_call_id=call, tool="bash", input={"command": command},
            complete=True,
        )  # fmt: skip

    def starts(self, parent: int, *argv: str, at: float = 0.5, replaced: bool = False) -> int:
        """At this second of the minute the run began in."""
        self._programs += 1
        self.entries.append(
            {
                **{"ts": _second(at), "type": "process_start", "process": self._programs},
                **{"parent": parent, "replaced": replaced, "exe": f"/usr/bin/{argv[0]}"},
                **{"argv": list(argv), "argv_truncated": False, "started_at": _second(at)},
            }
        )
        return self._programs

    def ends(self, process: int, at: float = 1.0, **how: int) -> None:
        self.entries.append(
            {
                **{"ts": _second(at), "type": "process_exit", "process": process},
                **{"exit_code": None, "signal": None, **how, "ended_at": _second(at)},
            }
        )

    def boot(self, task: str) -> int:
        """The box's first programs, the last of which is the agent."""
        shell = self.starts(0, "setpriv", at=-9)
        run = self.starts(shell, "/bin/sh", "-c", task, at=-8)
        return self.starts(run, "agent", at=-7)

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        return Page("one", after, self.entries[after:], 0, "ended")

    def forget(self, run_id: str) -> None:
        pass


def _second(at: float) -> str:
    time = datetime(2026, 12, 25, 10, tzinfo=UTC) + timedelta(seconds=at)
    return time.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Run:
    def __init__(self, client: TestClient, gate: Path, workspace: Path) -> None:
        self.client, self._gate = client, gate
        self.task = f"while [ ! -e {gate} ]; do sleep 0.05; done; exit 3"
        self.id = str(
            client.post(
                "/v1/runs",
                json={
                    "agent": "scripted",
                    "workspace_repository": workspace.as_uri(),
                    "base_commit": SCENARIO_BASE_COMMIT,
                    "task": self.task,
                },
            ).json()["run_id"]
        )

    def end(self) -> None:
        """Returns when it has ended: whoever follows it from now on gets its whole log at once,
        and not in the pieces in which the service happened to read it."""
        self._gate.touch()
        assert soon(lambda: self.client.get(f"/v1/runs/{self.id}").json()["status"] != "running")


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


def test_amp_follow_shows_below_a_tool_call_the_tree_of_what_it_started(
    run: Run, traffic: Traffic
) -> None:
    agent = traffic.boot(run.task)
    traffic.asks("toolu_1", "make test")
    shell = traffic.starts(agent, "sh", "-c", "make test")
    make = traffic.starts(shell, "make", "test", replaced=True)
    for number in range(150):
        cc = traffic.starts(make, "cc", "-c", f"{number}.c", at=1)
        traffic.ends(traffic.starts(cc, "as", f"{number}.s", at=1.1), at=1.2, exit_code=0)
        traffic.ends(cc, at=1.5 + number / 100, exit_code=int(number == 7))
    runner = traffic.starts(make, "python", "run tests.py", at=3)
    traffic.ends(traffic.starts(runner, "crash", at=3), at=3.5, signal=11)
    traffic.ends(runner, at=4)
    traffic.ends(make, at=4.5, exit_code=2)
    traffic.says("tool_result", tool_call_id="toolu_1", text="", is_error=True, omitted=[])
    run.end()
    following = Following(run)
    assert following.ended() == 7

    call, result = 4, 4 + 1 + 2 + 150 * 4 + 5
    assert following.out.getvalue().startswith(
        f"    {call}  2026-12-25T10:00:00.000Z tool call bash (toolu_1)\n"
        "       command: make test\n"
        "       programs:\n"
        "         sh -c 'make test'  [went on as another program]\n"
        "           make test  [exit 2, 4.0 s]\n"
        "             cc, 150 times  [149 exit 0, 1 exit 1, 0.5 to 2.0 s]  first: cc -c 0.c\n"
        "               as, 150 times  [150 exit 0, 0.1 to 0.1 s]  first: as 0.s\n"
        "             python 'run tests.py'  [killed, or ended in an unknown way, 1.0 s]\n"
        "               crash  [signal 11, 0.5 s]\n"
        f"  {result}  2026-12-25T10:00:00.000Z tool result (toolu_1) failed\n"
        "       programs of the run itself:\n"
        "         setpriv  [running]\n"
    )


def test_amp_follow_marks_the_programs_whose_tool_call_is_not_certain(
    run: Run, traffic: Traffic
) -> None:
    agent = traffic.boot(run.task)
    traffic.asks("toolu_1", "one")
    traffic.asks("toolu_2", "two")
    traffic.ends(traffic.starts(agent, "either"), exit_code=0)
    run.end()
    following = Following(run)
    following.ended()

    assert following.out.getvalue().endswith(
        "       programs whose tool call is not certain:\n"
        "         either  [exit 0, 0.5 s]  (started by agent)\n"
    )


def test_amp_follow_shows_a_program_while_it_runs_and_its_end_later(
    run: Run, traffic: Traffic
) -> None:
    agent = traffic.boot(run.task)
    following = Following(run)
    assert soon(lambda: "programs of the run itself" in following.out.getvalue())

    traffic.asks("toolu_1", "serve")
    serve = traffic.starts(agent, "serve")
    assert soon(lambda: "serve  [running]" in following.out.getvalue())
    assert following.code is None
    traffic.starts(serve, "worker")
    assert soon(lambda: "worker  [running]  (started by serve)" in following.out.getvalue())
    traffic.ends(serve, at=20.5, exit_code=1)
    assert soon(lambda: "serve  [exit 1, 20.0 s]" in following.out.getvalue())
    run.end()
    following.ended()

    shown = following.out.getvalue()
    assert shown[shown.index("       programs of tool call") :] == (
        "       programs of tool call 4 (toolu_1):\n"
        "         serve  [running]\n"
        "       programs of tool call 4 (toolu_1):\n"
        "         worker  [running]  (started by serve)\n"
        "       programs of tool call 4 (toolu_1), ended since:\n"
        "         serve  [exit 1, 20.0 s]\n"
    )


def test_a_command_line_cannot_act_on_the_terminal_or_flood_it(run: Run, traffic: Traffic) -> None:
    agent = traffic.boot(run.task)
    traffic.asks("toolu_1", "x")
    evil = traffic.starts(agent, "sh", "\x1b[2J\n    9  2026 model message", "x" * 100_000)
    for _ in range(3000):
        evil = traffic.starts(evil, "sh")
    run.end()
    following = Following(run)
    following.ended()

    shown = following.out.getvalue()
    assert all(c.isprintable() or c == "\n" for c in shown)
    lines = [line for line in shown.splitlines() if not line.startswith("       ")]
    assert [line.split()[0] for line in lines] == ["4"]
    assert "sh '\\x1b[2J\\n    9  2026 model message' xxx" in shown
    assert "(2941 more programs: --json)" in shown
    assert max(map(len, shown.splitlines())) < 400
