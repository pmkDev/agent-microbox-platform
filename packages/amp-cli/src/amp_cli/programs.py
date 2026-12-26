"""How ``amp follow`` shows a run's log: each entry, and below each tool call the tree of the
programs it started (``docs/run-interface.md``, Programs and their tool calls).

The log has an entry for each start and each end of a program. They become one line per
program, below the one that started it, with its result and how long it ran. More than
:data:`FEW` starts of the same program by the same one are one line, and so is what they
started; ``--json`` has them all.

What there is at once is shown at once: of a run that has ended, or that somebody joins late,
every tool call with its whole tree. While a run goes on, a tool call's programs follow it when
all of them have ended, or after :data:`PATIENCE_S`, and then again what is new.
"""

import shlex
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, TextIO

from amp_cli.follow import Entry, harmless, show

#: So many starts of the same program are shown one by one.
FEW = 3
#: How long a program that goes on is waited for before it is shown as running.
PATIENCE_S = 2.0
#: How many lines one tree has at most, and how long and how far to the right they get.
MAX_PROGRAMS = 60
MAX_COMMAND = 160
MAX_DEPTH = 20

_OF_THE_RUN = "programs of the run itself"
_UNCERTAIN = "programs whose tool call is not certain"


@dataclass(eq=False)
class _Program:
    entry: Entry
    #: The heading of the tree it belongs in.
    tree: str
    parent: "_Program | None"
    arrived: float
    exit: Entry | None = None
    #: Another program took over its process.
    replaced: bool = False
    shown: bool = False

    @property
    def over(self) -> bool:
        return self.replaced or self.exit is not None

    @property
    def command(self) -> str:
        line = shlex.join(map(str, self.entry["argv"]))
        cut = "..." if len(line) > MAX_COMMAND else ""
        return harmless(line[:MAX_COMMAND], breaks=False) + cut

    @property
    def result(self) -> str:
        if self.exit is None:
            return "went on as another program" if self.replaced else "running"
        if self.exit.get("exit_code") is not None:
            return f"exit {self.exit['exit_code']}"
        if self.exit.get("signal") is not None:
            return f"signal {self.exit['signal']}"
        return "killed, or ended in an unknown way"

    @property
    def seconds(self) -> float | None:
        if self.exit is None:
            return None
        return max(0.0, _time(self.exit["ended_at"]) - _time(self.entry["started_at"]))


@dataclass
class _Tree:
    """The programs under one heading that there is something to say about."""

    new: list[_Program] = field(default_factory=lambda: [])
    #: They were shown as running.
    over: list[_Program] = field(default_factory=lambda: [])

    def ready(self) -> bool:
        waiting = [program.arrived for program in self.new if not program.over]
        return not waiting or time.monotonic() - min(waiting) >= PATIENCE_S


class RunView:
    """Give it every entry, None when there is no further one yet, and :meth:`end` it."""

    def __init__(self, out: TextIO) -> None:
        self._out = out
        self._entries: list[Entry] = []
        self._programs: dict[int, _Program] = {}
        self._trees: dict[str, _Tree] = {}
        #: The heading for the programs of a tool call, by its id: of the last with this id.
        self._calls: dict[str, str] = {}
        self._joined = False

    def take(self, entry: Entry | None) -> None:
        if entry is None:
            self._show(whole=not self._joined)
            self._joined = True
        elif entry.get("type") == "process_start":
            self._started(entry)
        elif entry.get("type") == "process_exit":
            self._ended(entry)
        else:
            if entry.get("type") == "tool_call":
                self._calls[str(entry.get("tool_call_id"))] = _heading(entry)
            self._entries.append(entry)

    def end(self) -> None:
        """The run has ended: show what is left."""
        self._show(whole=True)

    def _started(self, entry: Entry) -> None:
        parent = self._programs.get(entry["parent"])
        if parent is not None and entry["replaced"]:
            parent.replaced = True
        call = entry.get("tool_call_id")
        if call is not None:
            heading = self._calls.get(str(call), f"programs of tool call ({call})")
        else:
            heading = _UNCERTAIN if entry.get("uncertain") else _OF_THE_RUN
        program = _Program(entry, heading, parent, time.monotonic())
        self._programs[entry["process"]] = program
        self._trees.setdefault(heading, _Tree()).new.append(program)

    def _ended(self, entry: Entry) -> None:
        program = self._programs.get(entry["process"])
        if program is None:
            return
        program.exit = entry
        if program.shown:
            self._trees.setdefault(program.tree, _Tree()).over.append(program)

    def _show(self, *, whole: bool) -> None:
        trees = {
            heading: self._trees.pop(heading)
            for heading in list(self._trees)
            if whole or self._trees[heading].ready()
        }
        for entry in self._entries:
            show(entry, self._out)
            heading = _heading(entry) if entry.get("type") == "tool_call" else None
            if heading in trees:
                self._tree("programs", trees.pop(heading))
        self._entries = []
        for heading, tree in trees.items():
            self._tree(heading, tree)
        self._out.flush()

    def _tree(self, heading: str, tree: _Tree) -> None:
        if tree.new:
            print(f"       {harmless(heading, breaks=False)}:", file=self._out)
            self._lines(tree.new)
        if tree.over:
            print(f"       {harmless(heading, breaks=False)}, ended since:", file=self._out)
            for program in tree.over:
                program.parent = None
            self._lines(tree.over)

    def _lines(self, programs: Sequence[_Program]) -> None:
        here = set(programs)
        children: dict[_Program | None, list[_Program]] = {}
        for program in programs:
            below = program.parent if program.parent in here else None
            children.setdefault(below, []).append(program)
        left = len(programs)
        # Not by recursion: the agent decides how deep it goes.
        waiting = [(0, group) for group in reversed(_groups(children[None]))]
        for _ in range(MAX_PROGRAMS):
            if not waiting:
                break
            depth, group = waiting.pop()
            left -= len(group)
            print(
                f"         {'  ' * min(depth, MAX_DEPTH)}{_line(group, origin=depth == 0)}",
                file=self._out,
            )
            started = [child for program in group for child in children.get(program, [])]
            waiting += [(depth + 1, below) for below in reversed(_groups(started))]
        if left:
            print(f"         ({left} more programs: --json)", file=self._out)
        for program in programs:
            program.shown = True


def _heading(call: Entry) -> str:
    # With its sequence number: an id can come again.
    return f"programs of tool call {call.get('sequence')} ({call.get('tool_call_id')})"


def _groups(programs: Iterable[_Program]) -> list[list[_Program]]:
    """Those to be one line each, in the order of the first of each."""
    same: dict[object, list[_Program]] = {}
    for program in programs:
        same.setdefault(program.entry["exe"], []).append(program)
    groups = [
        part
        for group in same.values()
        for part in ([group] if len(group) > FEW else [[program] for program in group])
    ]
    return sorted(groups, key=lambda group: group[0].entry["process"])


def _line(group: Sequence[_Program], *, origin: bool) -> str:
    """``origin``: with what started it, where that is not in the lines above and says more
    than the heading."""
    [first, *more] = group
    times = [program.seconds for program in group if program.seconds is not None]
    if not more:
        above = first.parent if origin else None
        if above is not None and first.tree in (above.tree, _UNCERTAIN):
            came_from = f"  (started by {above.command})"
        else:
            came_from = ""
        lasted = f", {times[0]:.1f} s" if times else ""
        return f"{first.command}  [{first.result}{lasted}]{came_from}"
    results: dict[str, int] = {}
    for program in group:
        results[program.result] = results.get(program.result, 0) + 1
    counted = ", ".join(f"{count} {result}" for result, count in results.items())
    lasted = f", {min(times):.1f} to {max(times):.1f} s" if times else ""
    name = harmless(PurePosixPath(str(first.entry["exe"])).name, breaks=False)
    return f"{name}, {len(group)} times  [{counted}{lasted}]  first: {first.command}"


def _time(value: Any) -> float:
    return datetime.fromisoformat(str(value)).timestamp()
