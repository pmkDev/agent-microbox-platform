"""Which tool call started which program, for the run log (ADR-0017, amendment for #57).

The process recorder says which program started which; nobody says which tool call the agent
was carrying out. :class:`ProcessTree` works it out while the entries arrive, and gives every
``process_start`` a ``tool_call_id``, ``uncertain`` and ``uncertain_because``. It never guesses:

- **Ancestry.** What a tool call's program starts belongs to that tool call, also when it is
  still running after the call's result.
- **Time.** A program that the agent itself started belongs to a tool call when that was the
  only one open: asked for by the model, and its result not told yet. "The agent itself" is
  the one program that can have asked: the only one that ran in the box when the model asked,
  whoever started the others and whether they ran above or below it. Not counted are what
  that tool call itself started, which can seem to run before it, the platform's own
  programs and the shell in which the platform starts the task. A shell cannot ask by
  itself: the model answers over TLS, for which it needs a program, and that counts.
- **Order.** The first program of the agent belongs to no tool call, whatever the clocks say:
  somebody must have asked before, and nobody was there. It is often reported only after its
  first tool call, because the recorder collects its reports for 100 ms (#115).
- Anything else has no tool call: for certain when no tool call was near in time, otherwise
  ``uncertain``, with one of the reasons below.

Times of programs are the box's clock, those of tool calls the platform's. The box's was seen
to be some milliseconds behind, which nobody can tell from the time a report takes. So what
starts just before a tool call by these times is uncertain. When the clocks are seen to
differ, time decides nothing any more.
"""

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from amp_sandbox.microvm_runner import TASK_SHELL

Entry = Mapping[str, Any]

#: How much earlier than it was a start can seem to be: the box's clock moves in steps of
#: 4 ms, and both times are cut to milliseconds.
_COARSE_MS = 5
#: Within this distance of a tool call, but outside it, the clocks do not decide.
_NEAR_MS = 1000
#: How long after its result a tool call is remembered, for starts that are reported late.
_LATE_MS = 60_000
#: With more programs running than this, nobody looks for the one that asked, and with more
#: open tool calls, time does not decide.
_MANY = 100


class Doubt(StrEnum):
    """Why a program is uncertain, as the log says it (docs/run-interface.md)."""

    UNKNOWN_PARENT = "unknown_parent"
    ENTRIES_MISSING = "entries_missing"
    CLOCKS_DIFFER = "clocks_differ"
    REPORTED_LATE = "reported_late"
    NEAR_TOOL_CALL = "near_tool_call"
    SEVERAL_TOOL_CALLS = "several_tool_calls"
    OTHER_PROGRAM = "other_program"


@dataclass(eq=False)
class _Process:
    """One process: a program that replaces another in it is the same one."""

    #: Of the platform's own programs in the box: what starts the agent, and what runs next to
    #: it. ``agent`` is what the run's task started.
    part: str
    tool_call: "_Call | None"
    #: Why it is uncertain. None: it is not.
    doubt: Doubt | None
    started: int
    parent: "_Process | None"
    #: The shell in which the platform starts the task, until a program takes its place.
    task_shell: bool = False


@dataclass(eq=False)
class _Call:
    #: Not unique: a model can give two tool calls one ID.
    name: str
    start: int
    #: The programs that can have asked for it. None: too many to say.
    askers: set[_Process] | None
    end: int | None = None


class ProcessTree:
    """One run's. Give it every entry in the log's order."""

    def __init__(self) -> None:
        #: By the number of each start, those that replaced one included.
        self._processes: dict[int, _Process] = {}
        #: Those that can ask the model now.
        self._running: set[_Process] = set()
        #: Whether there was ever one that could.
        self._agent_ran = False
        self._open: dict[str, _Call] = {}
        self._closed: deque[_Call] = deque()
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
            self._ended(entry)
        elif kind == "process_start":
            process = self._started(entry)
            return {
                **entry,
                "tool_call_id": process.tool_call.name if process.tool_call else None,
                "uncertain": process.doubt is not None,
                "uncertain_because": process.doubt,
            }
        return entry

    # --- the tool calls -------------------------------------------------------------------

    def _asked(self, entry: Entry) -> None:
        name, now = entry.get("tool_call_id"), _milliseconds(entry.get("ts"))
        if not isinstance(name, str) or now is None or name in self._open:
            return self.lost()
        askers = set(self._running) if len(self._running) <= _MANY else None
        self._open[name] = _Call(name, now, askers)
        if len(self._open) > _MANY:
            return self.lost()
        while self._closed and (self._closed[0].end or 0) < now - _LATE_MS:
            self._forgotten = self._closed.popleft().end or 0

    def _told(self, entry: Entry) -> None:
        call = self._open.pop(str(entry.get("tool_call_id")), None)
        if call is None:
            return
        call.end = _milliseconds(entry.get("ts"))
        if call.end is None:
            return self.lost()
        self._closed.append(call)

    def _calls(self) -> list[_Call]:
        return [*self._closed, *self._open.values()]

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
            process.task_shell = False
        elif above == 0:
            process = _Process("platform", None, None, started, None)
        elif parent is None:
            process = _Process("agent", None, Doubt.UNKNOWN_PARENT, started, None)
        elif parent.part == "platform":
            # The loop next to the agent (agent_command) is a child of what starts it, too. The
            # task itself is not compared: it can be reported with something replaced in it.
            is_task = parent.parent is None and tuple(entry["argv"][:2]) == TASK_SHELL
            part = "agent" if is_task else "platform"
            process = _Process(part, None, None, started, parent, task_shell=is_task)
        elif parent.tool_call is not None or parent.doubt is not None:
            process = _Process("agent", parent.tool_call, parent.doubt, started, parent)
        elif self._timed and not self._agent_ran:
            process = _Process("agent", None, None, started, parent)
        else:
            tool_call, doubt = self._by_time(parent, started)
            process = _Process("agent", tool_call, doubt, started, parent)
        self._processes[number] = process
        if process.part == "agent" and not process.task_shell:
            self._running.add(process)
            self._agent_ran = True
            for call in self._calls():
                # What a tool call started cannot have asked for it.
                if call.askers is None or call is process.tool_call:
                    continue
                if process.started <= call.start + _COARSE_MS:
                    call.askers.add(process)
        return process

    def _ended(self, entry: Entry) -> None:
        process, ended = self._processes.get(entry["process"]), _milliseconds(entry["ended_at"])
        if process is None or ended is None:
            return
        self._running.discard(process)
        for call in self._calls():
            if call.askers is not None and ended < call.start - _COARSE_MS:
                call.askers.discard(process)

    def _by_time(self, parent: _Process, started: int) -> tuple[_Call | None, Doubt | None]:
        """The tool call for which ``parent`` started a program then, and why that is
        uncertain, if it is."""
        if not self._timed:
            return None, Doubt.ENTRIES_MISSING
        if not self._clocks_agree():
            return None, Doubt.CLOCKS_DIFFER
        if started <= self._forgotten:
            return None, Doubt.REPORTED_LATE
        calls = self._calls()
        during = [
            call
            for call in calls
            if call.start - _COARSE_MS <= started and (call.end is None or started <= call.end)
        ]
        if not during:
            near = any(
                started < call.start <= started + _NEAR_MS
                or (call.end is not None and started - _NEAR_MS <= call.end < started)
                for call in calls
            )
            return None, Doubt.NEAR_TOOL_CALL if near else None
        [call, *others] = during
        if others:
            return None, Doubt.SEVERAL_TOOL_CALLS
        if call.askers != {parent}:
            return None, Doubt.OTHER_PROGRAM
        return call, None

    def _clocks_agree(self) -> bool:
        return -_COARSE_MS <= self._delay <= _NEAR_MS


def _milliseconds(time: object) -> int | None:
    try:
        return round(datetime.fromisoformat(str(time)).timestamp() * 1000)
    except ValueError:
        return None
