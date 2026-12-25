"""Which tool call started which program, for the run log (ADR-0017, amendment for #57).

The process recorder says which program started which; nobody says which tool call the agent
was carrying out. :class:`ProcessTree` works it out while the entries arrive, and gives every
``process_start`` a ``tool_call_id`` and ``uncertain``. It never guesses:

- **Ancestry.** What a tool call's program starts belongs to that tool call, also when it is
  still running after the call's result.
- **Time.** A program that the agent itself started belongs to a tool call when that was the
  only one open: asked for by the model, and its result not told yet. "The agent itself" is
  the one program that can have asked: of the agent's own programs, started by no tool call,
  the only one that ran when the model asked and had none of the others running below it.
- Anything else has no tool call: for certain when no tool call was near in time, otherwise
  ``uncertain``. That is so with two open tool calls, two programs that can have asked, a
  parent the kernel did not report, and from the first ``gap`` on.

Times of programs are the box's clock, those of tool calls the platform's. Both are the
node's; when they are seen to differ, time decides nothing any more.
"""

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

Entry = Mapping[str, Any]

#: How much earlier than it was a start can seem to be: the box's clock moves in steps of
#: 4 ms, and both times are cut to milliseconds.
_COARSE_MS = 5
#: Within this distance of a tool call, but outside it, the clocks do not decide.
_NEAR_MS = 1000
#: How long after its result a tool call is remembered, for starts that are reported late.
_LATE_MS = 60_000
#: With more programs of its own than this, nobody says which of them the agent is, and with
#: more open tool calls, time does not decide.
_MANY = 100
#: And with this many the tree gives up deciding by time: the agent chooses the number.
_TOO_MANY = 10_000


@dataclass
class _Call:
    start: int
    end: int | None = None


@dataclass(eq=False)
class _Process:
    """One process: a program that replaces another in it is the same one."""

    #: Of the platform's own programs in the box: what starts the agent, and what runs next to
    #: it. ``agent`` is what the run's task started.
    part: str
    tool_call: str | None
    uncertain: bool
    started: int
    parent: "_Process | None"
    ended: int | None = None

    def ran_at(self, moment: int) -> bool:
        return self.started <= moment + _COARSE_MS and (
            self.ended is None or self.ended >= moment - _COARSE_MS
        )


class ProcessTree:
    """One run's. Give it every entry in the log's order."""

    def __init__(self, task: str) -> None:
        #: How the box starts the task (amp_sandbox.microvm_runner, agent_command).
        self._task = ["/bin/sh", "-c", task]
        #: By the number of each start, those that replaced one included.
        self._processes: dict[int, _Process] = {}
        #: The agent's that no tool call is known to have started, by identity.
        self._own: dict[int, _Process] = {}
        #: How many of them there may be before those that have ended are looked for.
        self._crowded = 1000
        self._open: dict[str, _Call] = {}
        self._closed: deque[tuple[str, _Call]] = deque()
        #: No tool call that ended by then is remembered.
        self._forgotten = 0
        #: Whether time still decides.
        self._timed = True
        #: The least time a report took: what the clocks differ by at most.
        self._delay = _LATE_MS

    def lost(self) -> None:
        """Entries are missing here, or can be."""
        self._timed = False

    def place(self, entry: Entry) -> Entry:
        """``entry``; a ``process_start`` with its tool call."""
        kind = entry.get("type")
        if kind == "gap":
            self.lost()
        elif kind == "tool_call" and entry.get("complete") is True:
            self._asked(entry)
        elif kind == "tool_result":
            self._told(entry)
        elif kind == "process_exit":
            ended = self._processes.get(entry["process"])
            if ended is not None:
                ended.ended = _milliseconds(entry["ended_at"])
        elif kind == "process_start":
            process = self._started(entry)
            return {
                **entry,
                "tool_call_id": process.tool_call,
                "uncertain": process.uncertain,
            }
        return entry

    # --- the tool calls -------------------------------------------------------------------

    def _asked(self, entry: Entry) -> None:
        name, now = entry.get("tool_call_id"), _milliseconds(entry.get("ts"))
        if not isinstance(name, str) or now is None or name in self._open:
            return self.lost()
        self._open[name] = _Call(now)
        if len(self._open) > _MANY:
            return self.lost()
        while self._closed and (self._closed[0][1].end or 0) < now - _LATE_MS:
            self._forgotten = self._closed.popleft()[1].end or 0
        self._forget_ended(now)

    def _told(self, entry: Entry) -> None:
        call = self._open.pop(str(entry.get("tool_call_id")), None)
        if call is None:
            return
        call.end = _milliseconds(entry.get("ts"))
        if call.end is None:
            return self.lost()
        self._closed.append((str(entry["tool_call_id"]), call))

    def _calls(self) -> list[tuple[str, _Call]]:
        return [*self._closed, *self._open.items()]

    # --- the processes --------------------------------------------------------------------

    def _started(self, entry: Entry) -> _Process:
        started, seen = _milliseconds(entry["started_at"]), _milliseconds(entry.get("ts"))
        if started is None or seen is None:
            self.lost()
            started = seen = 0
        self._delay = min(seen - started, self._delay)
        number, above = entry["process"], entry["parent"]
        parent = self._processes.get(above)
        if parent is not None and entry["replaced"]:
            process = parent
        elif above == 0:
            process = _Process("platform", None, False, started, None)
        elif parent is None:
            process = _Process("agent", None, True, started, None)
        elif parent.part == "platform":
            # The loop next to the agent (agent_command) is a child of what starts it, too.
            is_task = parent.parent is None and entry["argv"] == self._task
            process = _Process("agent" if is_task else "platform", None, False, started, parent)
        elif parent.tool_call is not None or parent.uncertain:
            process = _Process("agent", parent.tool_call, parent.uncertain, started, parent)
        else:
            tool_call, uncertain = self._by_time(parent, started)
            process = _Process("agent", tool_call, uncertain, started, parent)
        self._processes[number] = process
        if process.part == "agent" and process.tool_call is None:
            self._own[id(process)] = process
            if len(self._own) > self._crowded:
                self._forget_ended(started - _NEAR_MS)
        return process

    def _forget_ended(self, now: int) -> None:
        """Who can have asked is looked for among those that ran at the start of a call: of
        those there are, or of a later one than ``now``."""
        first = min((call.start for _, call in self._calls()), default=now)
        self._own = {
            key: process
            for key, process in self._own.items()
            if process.ended is None or process.ended >= first - _COARSE_MS
        }
        self._crowded = max(1000, 2 * len(self._own))
        if len(self._own) > _TOO_MANY:
            self._own.clear()
            self.lost()

    def _by_time(self, parent: _Process, started: int) -> tuple[str | None, bool]:
        """The tool call for which ``parent`` started a program then, and whether that is
        uncertain."""
        if not self._timed or not self._clocks_agree() or started <= self._forgotten:
            return None, True
        calls = self._calls()
        during = [
            (name, call)
            for name, call in calls
            if call.start - _COARSE_MS <= started and (call.end is None or started <= call.end)
        ]
        if not during:
            near = any(
                started < call.start <= started + _NEAR_MS
                or (call.end is not None and started - _NEAR_MS <= call.end < started)
                for _, call in calls
            )
            return None, near
        [(name, call), *others] = during
        if others or not self._asked_for(call, parent):
            return None, True
        return name, False

    def _asked_for(self, call: _Call, process: _Process) -> bool:
        """Whether only ``process`` can have got ``call`` from the model."""
        if len(self._own) > _MANY:
            return False
        ran = [each for each in self._own.values() if each.ran_at(call.start)]
        above = {id(each.parent) for each in ran}
        return [each for each in ran if id(each) not in above] == [process]

    def _clocks_agree(self) -> bool:
        return -_COARSE_MS <= self._delay <= _NEAR_MS


def _milliseconds(time: object) -> int | None:
    try:
        return round(datetime.fromisoformat(str(time)).timestamp() * 1000)
    except ValueError:
        return None
