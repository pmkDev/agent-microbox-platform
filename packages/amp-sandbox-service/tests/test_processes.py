"""The programs of a run in its log: each with the tool call that started it, or marked.

The entries come from a scripted source, with the times that the test gives them, in
milliseconds of a run's life: those of tool calls by the platform's clock, those of programs
by the box's.
"""

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from amp_sandbox.fake import FakeBackend
from amp_sandbox.microvm_runner import agent_command
from amp_sandbox_service.app import create_app
from amp_sandbox_service.run_log import Page
from amp_sandbox_service.storage import FilesystemObjectStore
from starlette.testclient import TestClient

Entry = dict[str, Any]
TASK = "true"
#: Where the agent is a program of its own: ``python agent.py``.
AGENT = 4


def at(moment: int) -> str:
    time = datetime(2026, 12, 25, 10, tzinfo=UTC) + timedelta(milliseconds=moment)
    return time.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Script:
    """What the source says, in the order in which it saw it."""

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self._started = 0
        self.recording = "ended"

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        return Page("one", after, self.entries[after:], 0, self.recording)

    def forget(self, run_id: str) -> None:
        pass

    def asks(self, moment: int, call: str, *, complete: bool = True) -> None:
        self.entries.append(
            {
                **{"ts": at(moment), "model_call": 1, "type": "tool_call", "tool": "bash"},
                **{"tool_call_id": call, "input": {}, "complete": complete},
            }
        )

    def tells(self, moment: int, call: str) -> None:
        self.entries.append(
            {
                **{"ts": at(moment), "model_call": 2, "type": "tool_result", "text": ""},
                **{"tool_call_id": call, "is_error": False, "omitted": []},
            }
        )

    def gap(self, source: str) -> None:
        self.entries.append({"ts": at(0), "type": "gap", "source": source, "text": "?"})

    def starts(
        self,
        moment: int,
        parent: int | None,
        *argv: str,
        replaced: bool = False,
        after: int = 100,
    ) -> int:
        """A program's number; it is reported ``after`` it started."""
        self._started += 1
        self.entries.append(
            {
                **{"ts": at(moment + after), "type": "process_start", "process": self._started},
                **{"parent": parent, "replaced": replaced, "exe": argv[0], "argv": list(argv)},
                **{"argv_truncated": False, "started_at": at(moment)},
            }
        )
        return self._started

    def ends(self, moment: int, process: int) -> None:
        self.entries.append(
            {
                **{"ts": at(moment + 200), "type": "process_exit", "process": process},
                **{"exit_code": 0, "signal": None, "ended_at": at(moment)},
            }
        )

    def boot(self) -> None:
        """What every run's box starts first: the way to the agent's user, the task's shell
        with the platform's loop next to it, and here an agent of one program."""
        root = self.starts(0, 0, "setpriv", "microbox")
        shell = self.starts(5, root, "/bin/sh", "-c", agent_command(TASK), replaced=True)
        task = self.starts(10, shell, "/bin/sh", "-c", TASK)
        assert self.starts(20, task, "python", "agent.py") == AGENT


Placed = dict[int, tuple[str | None, bool]]


@pytest.fixture
def starts(
    agents_file: Path, body: dict[str, object], tmp_path: Path
) -> Callable[..., dict[int, Entry]]:
    """The entry of each program's start, from the log of a run."""

    def run(script: Script, *, task: str = TASK) -> dict[int, Entry]:
        app = create_app(
            agents_file=agents_file,
            backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
            store=FilesystemObjectStore(tmp_path / "store"),
            run_log=script,
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            run_id = client.post("/v1/runs", json={**body, "task": task}).json()["run_id"]
            while client.get(f"/v1/runs/{run_id}").json()["status"] == "running":
                time.sleep(0.02)
            log = client.get(f"/v1/runs/{run_id}/outputs/log").text
        entries = [json.loads(line) for line in log.split("\n") if line]
        return {entry["process"]: entry for entry in entries if entry["type"] == "process_start"}

    return run


@pytest.fixture
def placed(starts: Callable[..., dict[int, Entry]]) -> Callable[..., Placed]:
    """Each program's tool call and whether that is uncertain."""

    def run(script: Script, *, task: str = TASK) -> Placed:
        found = starts(script, task=task)
        return {n: (entry["tool_call_id"], entry["uncertain"]) for n, entry in found.items()}

    return run


NONE, MARKED = (None, False), (None, True)


def test_a_tool_call_has_every_program_that_its_script_started(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    shell = script.starts(5010, AGENT, "sh", "-c", "npm test")
    npm = script.starts(5015, shell, "npm", "test", replaced=True)
    node = script.starts(5100, npm, "node", "test.js")
    script.ends(5200, node)
    script.tells(5300, "one")
    script.ends(5250, npm)
    script.asks(9000, "two")
    second = script.starts(9010, AGENT, "ls")

    assert placed(script) == {
        **dict.fromkeys((1, 2, 3, AGENT), NONE),
        **dict.fromkeys((shell, npm, node), ("one", False)),
        second: ("two", False),
    }


@pytest.mark.parametrize(
    ("task", "reported"),
    [
        ("agent sk-ant-dummy-0000", "agent [REDACTED]"),
        ("agent microbox-placeholder-0", "agent microbox_placeholder_0"),
    ],
)
def test_a_task_that_is_not_reported_as_it_was_given_has_its_tool_calls(
    task: str, reported: str, placed: Callable[..., Placed]
) -> None:
    """The PII service replaces what is shaped like an Anthropic key, and the process recorder
    writes a secret's placeholder in another way (its protocol, ``argv``)."""
    script = Script()
    root = script.starts(0, 0, "/bin/sh", "-c", agent_command(reported))
    loop = script.starts(5, root, "sh", "-c", "echo $PPID")
    script.ends(6, loop)
    shell = script.starts(10, root, "/bin/sh", "-c", reported)
    agent = script.starts(20, shell, "agent")
    script.asks(5000, "one")
    tool = script.starts(5010, agent, "ls")

    found = placed(script, task=task)
    assert (found[loop], found[agent], found[tool]) == (NONE, NONE, ("one", False))


@pytest.mark.parametrize("moment", [4996, 5000, 5005, 5006])
def test_a_tool_call_has_every_program_that_the_agent_started_for_it(
    moment: int, placed: Callable[..., Placed]
) -> None:
    """Also when the first one started at once: what a tool call started did not ask for it."""
    script = Script()
    script.boot()
    script.asks(5000, "one")
    first = script.starts(moment, AGENT, "sh", "-c", "git status")
    below = script.starts(moment, first, "git", "status")
    for ended in (below, first):
        script.ends(5040, ended)
    second = script.starts(5050, AGENT, "git", "diff")

    found = placed(script)
    assert [found[n] for n in (first, below, second)] == [("one", False)] * 3


def test_what_an_earlier_tool_call_of_the_same_name_left_running_can_have_asked(
    placed: Callable[..., Placed],
) -> None:
    """A model can give two tool calls one ID, as the mock model does."""
    script = Script()
    script.boot()
    script.asks(5000, "one")
    server = script.starts(5010, AGENT, "sh", "serve.sh")
    script.tells(5300, "one")
    script.asks(9000, "one")
    script.ends(8900, server)
    helper = script.starts(8890, server, "node", "agent.js", after=200)
    own = script.starts(9100, AGENT, "ls")

    found = placed(script)
    assert (found[helper], found[own]) == (("one", False), MARKED)


def test_what_a_tool_call_left_running_stays_its_own(placed: Callable[..., Placed]) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    server = script.starts(5010, AGENT, "sh", "serve.sh")
    script.tells(5300, "one")
    later = script.starts(7000, server, "date")
    script.asks(9000, "two")
    during = script.starts(9500, server, "date")
    own = script.starts(9510, AGENT, "ls")

    found = placed(script)
    assert [found[n] for n in (server, later, during)] == [("one", False)] * 3
    # What still runs can have asked for the second one, too.
    assert found[own] == MARKED


def test_a_start_that_is_reported_late_goes_to_the_call_it_fell_into(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    script.tells(6000, "one")
    script.asks(9000, "two")
    late = script.starts(5500, AGENT, "make", after=3600)

    assert placed(script)[late] == ("one", False)


@pytest.mark.parametrize("delay", [150, 1500], ids=["just-late", "above-a-second"])
def test_an_agent_that_is_reported_after_it_asked_has_its_tool_calls(
    delay: int, placed: Callable[..., Placed]
) -> None:
    """The process recorder collects its reports for 100 ms, and an agent can have its first
    answer by then (#115). It ran before it asked, so no tool call started it."""
    script = Script()
    script.asks(145, "one")
    root = script.starts(0, 0, "setpriv", "microbox", after=delay)
    shell = script.starts(5, root, "/bin/sh", "-c", agent_command(TASK), replaced=True, after=delay)
    task = script.starts(5, shell, "/bin/sh", "-c", TASK, after=delay)
    agent = script.starts(10, task, "python", "agent.py", after=delay)
    tool = script.starts(150, agent, "sh", "build.sh", after=delay)
    below = script.starts(155, tool, "id", after=delay)
    script.tells(delay + 200, "one")
    after = script.starts(5000, agent, "uname")

    found = placed(script)
    assert found[agent] == NONE
    # With reports this late, nobody can say that the clocks agree.
    assert [found[n] for n in (tool, below)] == [("one", False) if delay < 1000 else MARKED] * 2
    assert found[after] == NONE


def test_a_second_program_that_is_reported_after_a_tool_call_is_marked(
    placed: Callable[..., Placed],
) -> None:
    """The first one can have asked, and the task's shell can have acted on the answer."""
    script = Script()
    root = script.starts(0, 0, "/bin/sh", "-c", agent_command(TASK))
    task = script.starts(5, root, "/bin/sh", "-c", TASK)
    script.asks(145, "one")
    curl = script.starts(10, task, "curl", after=150)
    script.ends(140, curl)
    second = script.starts(143, task, "sh", "act.sh")

    found = placed(script)
    assert [found[n] for n in (curl, second)] == [NONE, MARKED]


def test_the_first_program_after_a_gap_is_marked(placed: Callable[..., Placed]) -> None:
    script = Script()
    root = script.starts(0, 0, "/bin/sh", "-c", agent_command(TASK))
    task = script.starts(5, root, "/bin/sh", "-c", TASK)
    script.asks(145, "one")
    script.gap("process_starts")
    program = script.starts(10, task, "python", "agent.py", after=150)

    assert placed(script)[program] == MARKED


def test_the_log_says_why_a_program_is_uncertain(
    starts: Callable[..., dict[int, Entry]],
) -> None:
    script = Script()
    script.boot()
    script.asks(2000, "zero")
    sure = script.starts(2010, AGENT, "ls")
    script.ends(2020, sure)
    script.tells(2100, "zero")
    script.asks(5000, "one")
    # By the box's clock, which can be some milliseconds behind the platform's (#115).
    early = script.starts(4994, AGENT, "sh", "build.sh")
    below = script.starts(5010, early, "id")
    for ended in (below, early):
        script.ends(5020, ended)
    script.asks(5040, "two")
    either = script.starts(5050, AGENT, "ls")
    script.tells(5100, "one")
    script.tells(5100, "two")
    script.asks(9000, "three")
    helped = script.starts(9010, AGENT, "ls")
    orphan = script.starts(9020, None, "ls")
    script.gap("process_starts")
    last = script.starts(9030, AGENT, "ls")

    found = starts(script)
    assert {n: found[n]["uncertain_because"] for n in found} == {
        **dict.fromkeys((1, 2, 3, AGENT, sure)),
        **dict.fromkeys((early, below), "near_tool_call"),
        either: "several_tool_calls",
        helped: "other_program",
        orphan: "unknown_parent",
        last: "entries_missing",
    }
    assert all(e["uncertain"] is (e["uncertain_because"] is not None) for e in found.values())


def test_a_program_that_is_reported_after_its_time_is_forgotten_is_marked(
    starts: Callable[..., dict[int, Entry]],
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    script.tells(6000, "one")
    script.asks(70_000, "two")
    forgotten = script.starts(5500, AGENT, "make", after=65_000)

    found = starts(script)[forgotten]
    assert (found["tool_call_id"], found["uncertain_because"]) == (None, "reported_late")


def test_with_two_open_tool_calls_only_ancestry_decides(placed: Callable[..., Placed]) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    first = script.starts(5010, AGENT, "sh", "one.sh")
    script.asks(5020, "two")
    either = script.starts(5030, AGENT, "sh", "two.sh")
    below = script.starts(5040, either, "cat")
    surely = script.starts(5050, first, "cat")

    found = placed(script)
    assert [found[n] for n in (either, below)] == [MARKED, MARKED]
    assert [found[n] for n in (first, surely)] == [("one", False)] * 2


def test_the_platform_s_own_loop_belongs_to_no_tool_call(placed: Callable[..., Placed]) -> None:
    script = Script()
    script.boot()
    before = script.starts(30, 2, "sleep", "20")
    script.asks(5000, "one")
    during = script.starts(5010, 2, "sleep", "20")
    script.ends(5009, before)
    tool = script.starts(5020, AGENT, "ls")

    found = placed(script)
    assert [found[n] for n in (before, during, tool)] == [NONE, NONE, ("one", False)]


def test_what_follows_the_agent_is_not_put_under_its_last_tool_call(
    placed: Callable[..., Placed],
) -> None:
    """The model asked, the agent ended without an answer, and the task goes on."""
    script = Script()
    script.boot()
    script.asks(5000, "one")
    script.ends(5100, AGENT)
    after = script.starts(5110, 3, "git", "diff")

    assert placed(script)[after] == MARKED


def test_two_programs_that_can_have_asked_make_it_uncertain(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    other = script.starts(30, 3, "python", "other-agent.py")
    script.asks(5000, "one")
    either = script.starts(5010, AGENT, "ls")
    script.tells(5200, "one")
    for ended in (either, other):
        script.ends(6000, ended)
    script.asks(9000, "two")
    alone = script.starts(9010, AGENT, "ls")

    found = placed(script)
    assert (found[either], found[alone]) == (MARKED, ("two", False))


def test_a_helper_that_the_agent_keeps_running_can_have_asked_as_well(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    helper = script.starts(30, AGENT, "node", "mcp-server.js")
    script.asks(5000, "one")
    shell = script.starts(5010, AGENT, "bash", "-c", "make")
    make = script.starts(5020, shell, "make")
    of_the_helper = script.starts(5030, helper, "git", "status")
    script.tells(5200, "one")
    for ended in (of_the_helper, make, shell, helper):
        script.ends(5100, ended)
    script.asks(9000, "two")
    alone = script.starts(9010, AGENT, "ls")

    found = placed(script)
    assert [found[n] for n in (shell, make, of_the_helper)] == [MARKED] * 3
    assert found[alone] == ("two", False)


def test_a_program_above_the_agent_can_have_asked_as_well(placed: Callable[..., Placed]) -> None:
    """Only the shell that the platform starts for the task is known to wait."""
    script = Script()
    script.boot()
    agent = script.starts(30, AGENT, "node", "agent.js")
    script.asks(5000, "one")
    tool = script.starts(5010, agent, "ls")

    assert placed(script)[tool] == MARKED


def test_an_agent_that_takes_the_place_of_the_task_s_shell_can_have_asked(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    root = script.starts(0, 0, "/bin/sh", "-c", agent_command(TASK))
    task = script.starts(10, root, "/bin/sh", "-c", TASK)
    agent = script.starts(15, task, "python", "agent.py", replaced=True)
    script.asks(5000, "one")
    alone = script.starts(5010, agent, "ls")
    script.tells(5200, "one")
    script.ends(5100, alone)
    helper = script.starts(7000, agent, "node", "mcp-server.js")
    script.asks(9000, "two")
    of_the_helper = script.starts(9010, helper, "git", "status")

    found = placed(script)
    assert (found[alone], found[of_the_helper]) == (("one", False), MARKED)


def test_a_tool_call_with_very_many_programs_does_not_hide_the_agent(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    make = script.starts(5010, AGENT, "make")
    for compiler in [script.starts(5020, make, "cc") for _ in range(12_000)]:
        script.ends(5100, compiler)
    script.ends(5110, make)
    script.tells(5200, "one")
    script.asks(9000, "two")
    tool = script.starts(9010, AGENT, "ls")

    assert placed(script)[tool] == ("two", False)


def test_an_agent_that_replaces_itself_is_still_the_agent(placed: Callable[..., Placed]) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    again = script.starts(5010, AGENT, "python", "agent.py", replaced=True)
    tool = script.starts(5020, again, "ls")

    found = placed(script)
    assert (found[again], found[tool]) == (NONE, ("one", False))


def test_a_program_without_a_known_parent_is_marked_and_so_is_what_it_starts(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    orphan = script.starts(5010, None, "sh")
    child = script.starts(5020, orphan, "ls")
    unheard_of = script.starts(5030, 999, "ls")

    found = placed(script)
    assert [found[n] for n in (orphan, child, unheard_of)] == [MARKED] * 3


@pytest.mark.parametrize("source", ["model_traffic", "process_starts"])
def test_after_a_gap_only_ancestry_decides(source: str, placed: Callable[..., Placed]) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    shell = script.starts(5010, AGENT, "sh")
    script.gap(source)
    below = script.starts(5020, shell, "ls")
    beside = script.starts(5030, AGENT, "ls")

    found = placed(script)
    assert (found[below], found[beside]) == (("one", False), MARKED)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (2000, NONE),
        (4500, MARKED),
        (4996, ("one", False)),
        (6000, ("one", False)),
        (6001, MARKED),
        (7500, NONE),
    ],
)
def test_what_starts_near_a_tool_call_but_outside_it_is_marked(
    moment: int, expected: tuple[str | None, bool], placed: Callable[..., Placed]
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "one")
    script.tells(6000, "one")
    program = script.starts(moment, AGENT, "ls", after=9000 - moment)

    assert placed(script)[program] == expected


@pytest.mark.parametrize("ahead", [500, -5000], ids=["box-ahead", "box-behind"])
def test_clocks_that_differ_decide_nothing(
    ahead: int, starts: Callable[..., dict[int, Entry]]
) -> None:
    """A report arrives after its program started, and the first ones within a second."""
    script = Script()
    root = script.starts(ahead, 0, "setpriv", after=100 - ahead)
    task = script.starts(ahead, root, "/bin/sh", "-c", TASK, after=100 - ahead)
    agent = script.starts(ahead, task, "python", "agent.py", after=100 - ahead)
    script.asks(5000, "one")
    program = script.starts(5010 + ahead, agent, "ls", after=100 - ahead)

    found = starts(script)[program]
    assert (found["tool_call_id"], found["uncertain_because"]) == (None, "clocks_differ")


def test_a_tool_call_the_agent_got_only_in_part_starts_nothing(
    placed: Callable[..., Placed],
) -> None:
    script = Script()
    script.boot()
    script.asks(5000, "cut-off", complete=False)
    script.asks(8000, "one")
    program = script.starts(8010, AGENT, "ls")

    assert placed(script)[program] == ("one", False)


def test_very_many_programs_do_not_hold_up_the_log(placed: Callable[..., Placed]) -> None:
    script = Script()
    script.boot()
    for number in range(20_000):
        moment = 30 + number // 4
        script.ends(moment, script.starts(moment, AGENT, "true"))
    script.asks(9000, "one")
    tool = script.starts(9010, AGENT, "make")
    for number in range(20_000):
        script.starts(9011 + number // 4, tool, "true")

    found = placed(script)
    assert {found[number] for number in range(1, tool)} == {NONE}
    assert {found[number] for number in range(tool, len(found) + 1)} == {("one", False)}
