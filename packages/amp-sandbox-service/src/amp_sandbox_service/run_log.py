"""The run log: one ordered record of a run, collected by the platform while the run goes on
(ADR-0017; the format is in ``docs/run-interface.md``, The run log).

The PII service holds what the agent and the model told each other, and this service fetches
it (:class:`PiiServiceRunLog`), numbers it and keeps it with the run's other outputs. It is
the fetching side because no pod may connect to this service (ADR-0015).

A log never ends short without saying so: where entries are missing, or can be, stands an
entry of the type ``gap``. From the same place come the reports of the box's process recorder;
:mod:`amp_sandbox_service.processes` says which tool call each program belongs to.
"""

import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol, cast

from amp_sandbox_service.factory_state import ModelsAnswered
from amp_sandbox_service.processes import ProcessTree
from amp_sandbox_service.retention import LOG_FILE, RUNS
from amp_sandbox_service.storage import ObjectStore
from amp_sandbox_service.usage import GAPS, NOT_STORED, Usage

_LOG = logging.getLogger(__name__)

#: The version of the entries' format.
SCHEMA_VERSION = 1
#: How often a running run's log is fetched.
POLL_S = 1.0
#: How long the log of a run whose sandbox is gone waits for the last model call to end, or
#: for a source that does not answer.
DRAIN_S = 5.0
#: How much of a log one answer holds, unless a single entry is larger.
PAGE_BYTES = 4 * 1024 * 1024
_TIMEOUT_S = 10.0

Entry = Mapping[str, object]


class SourceError(Exception):
    """The source of a run log did not answer."""


@dataclass(frozen=True)
class Page:
    """What the source has after the first ``after`` entries of ``stream``: one unbroken
    record of the run. None when it has none."""

    stream: str | None
    after: int
    entries: Sequence[Entry]
    #: More entries may come, even if the run has ended.
    open_calls: int
    #: What there is of the box's process recorder: ``none``, ``open``, or ``ended`` once it
    #: has reported everything.
    recording: str = "none"


class ModelTraffic(Protocol):
    """Where the entries about a run's model traffic come from, and those about its
    processes."""

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        """What follows the first ``after`` entries of ``stream``, which are done with.
        Raises :class:`SourceError`."""
        ...

    def forget(self, run_id: str) -> None:
        """Drop what is left of a run whose log is complete. Raises :class:`SourceError`."""
        ...


class PiiServiceRunLog:
    """The PII service's ``POST /amp/v1/run-log``. The token is read for every request, so a
    rotated one is picked up."""

    def __init__(self, url: str, token_file: Path) -> None:
        if not url.startswith(("http://", "https://")):
            raise ValueError("the PII service's URL must be an http(s) URL")
        self._url = url.rstrip("/") + "/amp/v1/run-log"
        self._token_file = token_file
        # No proxy from the environment: the PII service is reached directly.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        return self._ask({"run_id": run_id, "stream": stream, "after": after})

    def forget(self, run_id: str) -> None:
        self._ask({"run_id": run_id, "stream": None, "after": 0, "done": True})

    def _ask(self, question: Mapping[str, object]) -> Page:
        try:
            token = self._token_file.read_text(encoding="utf-8").strip()
            request = urllib.request.Request(  # noqa: S310 - http(s), checked above
                self._url,
                data=json.dumps(question).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            with self._opener.open(request, timeout=_TIMEOUT_S) as answer:
                return _page(json.loads(answer.read()))
        except urllib.error.HTTPError as error:
            raise SourceError(f"the PII service answered {error.code}") from error
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
            # Its type only: a message can quote what was read.
            raise SourceError(f"no answer from the PII service ({type(error).__name__})") from error


def _page(fields: dict[str, Any]) -> Page:
    entries = cast(list[object], fields["entries"])
    if not all(isinstance(entry, dict) for entry in entries):
        raise TypeError("an entry must be an object")
    return Page(
        fields["stream"],
        int(fields["after"]),
        cast(list[Entry], entries),
        int(fields["open_calls"]),
        str(fields["recording"]),
    )


class RunLog:
    """One run's log. Entries are numbered from 1 in the order in which they arrive."""

    def __init__(self, store: ObjectStore, run_id: str) -> None:
        self.key = f"{RUNS}/{run_id}/{LOG_FILE}"
        self._store = store
        self._run_id = run_id
        self._lock = threading.Lock()
        #: Where each entry ends in the stored log.
        self._ends: list[int] = []
        #: The models that answered, and why they may not be all.
        self._models: set[str] = set()
        self._models_unknown: str | None = None
        self._usage = Usage()
        store.put(self.key, b"")

    def add(self, entries: Sequence[Entry]) -> None:
        with self._lock:
            lines = [
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "run_id": self._run_id,
                        "sequence": sequence,
                        **entry,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
                + b"\n"
                for sequence, entry in enumerate(entries, len(self._ends) + 1)
            ]
            self._store.append(self.key, b"".join(lines))
            for entry in entries:
                self._note(entry)
            end = self._ends[-1] if self._ends else 0
            for line in lines:
                end += len(line)
                self._ends.append(end)

    def _note(self, entry: Entry) -> None:
        kind = entry.get("type")
        if kind in _ANSWERS:
            model = entry.get("model")
            if isinstance(model, str):
                self._models.add(model)
            else:
                self._models_unknown = "an answer of the run did not name its model"
        elif kind == "usage":
            self._usage.add(entry)
        elif kind == "gap" and entry.get("source") == MODEL_TRAFFIC:
            self._models_unknown = GAPS
            self._usage.lacks(GAPS)

    def models_answered(self) -> ModelsAnswered:
        """The models that the answers in the log came from."""
        with self._lock:
            return ModelsAnswered(tuple(self._models), self._models_unknown)

    def usage(self, upstream: str | None, *, lost: bool) -> dict[str, object]:
        """What the run used by the entries in the log, and its cost at this model upstream.
        ``lost``: the log could not be stored whole."""
        with self._lock:
            if lost:
                self._usage.lacks(NOT_STORED)
            return self._usage.report(upstream)

    def gap(self, source: str, text: str) -> None:
        """Say that entries of ``source`` are missing here, or can be."""
        ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.add([{"ts": ts, "type": "gap", "source": source, "text": text}])

    def read(self, start: int) -> bytes:
        """The entries from the sequence number ``start`` on, as JSON lines: as many as fit in
        :data:`PAGE_BYTES`, at least one if there is one."""
        with self._lock:
            ends = list(self._ends)
        if start > len(ends):
            return b""
        begin = ends[start - 2] if start > 1 else 0
        fitting = [end for end in ends[start - 1 :] if end - begin <= PAGE_BYTES]
        return self._store.read(self.key, begin, max([ends[start - 1], *fitting[-1:]]))

    def chunks(self) -> Iterator[bytes]:
        """The whole log, as it is now, in pieces: also if it is deleted meanwhile. Raises
        KeyError when it has been."""
        with self._lock:
            size = self._ends[-1] if self._ends else 0
        return _pieces(self._store.open(self.key), size)


def _pieces(file: BinaryIO, size: int) -> Iterator[bytes]:
    with file:
        for begin in range(0, size, PAGE_BYTES):
            yield file.read(min(PAGE_BYTES, size - begin))


#: The entries that are (parts of) a model's answer.
_ANSWERS = frozenset({"model_message", "model_thinking", "tool_call"})
#: What :meth:`RunLog.gap` names.
MODEL_TRAFFIC = "model_traffic"
PROCESS_STARTS = "process_starts"
#: How a log ends whose recording is not complete.
_RECORDING_GAPS = {
    "none": "no process recorder reported: which programs ran is not in this log",
    "open": "the process recorder did not report its end, because the box was destroyed before"
    " or it ended early: programs can be missing",
    "unread": "the last reports of the process recorder could not be read: programs can be missing",
}


class _Collector:
    """Fetches one run's model traffic and process starts into its log until the run has
    ended."""

    def __init__(
        self, source: ModelTraffic, log: RunLog, run_id: str, no_recorder: str | None
    ) -> None:
        self._source, self._log, self._run_id = source, log, run_id
        self._gaps = _RECORDING_GAPS | ({"none": no_recorder} if no_recorder else {})
        self._tree = ProcessTree()
        self._recording = "none"
        self._ended = threading.Event()
        self._stream: str | None = None
        self._after = 0
        self._failure: Exception | None = None
        self._thread = threading.Thread(target=self._run, name=f"amp-log-{run_id}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def finish(self) -> None:
        """Collect the rest, now that the sandbox is gone. Raises what kept the log from
        being stored."""
        self._ended.set()
        self._thread.join()
        # Its room is for the runs that go on. If this fails, the source forgets it later.
        try:
            self._source.forget(self._run_id)
        except Exception as error:
            _LOG.warning("run %s: %s", self._run_id, error)
        if self._failure is not None:
            raise self._failure

    def _run(self) -> None:
        try:
            self._collect()
            if self._recording in self._gaps:
                self._log.gap(PROCESS_STARTS, self._gaps[self._recording])
        except Exception as error:
            _LOG.warning("run %s: cannot store its log: %s", self._run_id, error)
            self._failure = error

    def _read(self) -> Page:
        try:
            return self._source.read(self._run_id, self._stream, self._after)
        except SourceError:
            raise
        except Exception as error:
            # Whatever it is, it is no reason to stop collecting: nothing was acknowledged.
            _LOG.exception("run %s: cannot read its model traffic", self._run_id)
            raise SourceError(f"unexpected {type(error).__name__}") from error

    def _collect(self) -> None:
        deadline: float | None = None
        while True:
            ended = self._ended.is_set()  # before the read: what is said by now is in it
            if ended and deadline is None:
                deadline = time.monotonic() + DRAIN_S
            late = deadline is not None and time.monotonic() >= deadline
            try:
                page = self._read()
            except SourceError as error:
                if late:
                    _LOG.warning("run %s: %s", self._run_id, error)
                    self._log.gap(
                        MODEL_TRAFFIC,
                        f"the end of the model traffic could not be read: {error}",
                    )
                    return
            else:
                self._take(page)
                if page.entries:
                    continue
                if ended and page.open_calls == 0:
                    return
                if late:
                    self._log.gap(
                        MODEL_TRAFFIC,
                        "a model call of the run did not end: entries of it can be missing",
                    )
                    return
            if ended:
                time.sleep(min(POLL_S, DRAIN_S) / 10)
            else:
                self._ended.wait(POLL_S)

    def _take(self, page: Page) -> None:
        if self._stream is not None and (page.stream, page.after) != (self._stream, self._after):
            self._log.gap(
                MODEL_TRAFFIC,
                "the PII service lost its record of the run: entries can be missing here",
            )
            self._tree.lost()
        self._stream, self._after = page.stream, page.after
        if page.recording == "ended" and page.entries:
            # More of its reports can follow this page.
            self._recording = "unread"
        elif page.recording != "none":
            self._recording = page.recording
        if page.entries:
            self._log.add([self._tree.place(entry) for entry in page.entries])
            self._after += len(page.entries)


@contextmanager
def collecting(
    source: ModelTraffic | None, log: RunLog, run_id: str, no_recorder: str | None = None
) -> Generator[None]:
    """Collect ``run_id``'s model traffic and process starts into ``log`` while the block
    runs, and what is left of them after. ``no_recorder`` is why no process recorder will report,
    if that is known. Raises what kept the log from being stored."""
    if source is None:
        log.gap(MODEL_TRAFFIC, "the model traffic is not recorded on this platform")
        log.gap(PROCESS_STARTS, no_recorder or _RECORDING_GAPS["none"])
        yield
        return
    collector = _Collector(source, log, run_id, no_recorder)
    collector.start()
    try:
        yield
    finally:
        collector.finish()


def start_of(value: str | None) -> int:
    """The query parameter ``from``: a sequence number, 1 without one. ValueError if it is
    none."""
    if value is None:
        return 1
    if not value.isascii() or not value.isdigit() or len(value) > 18 or int(value) < 1:
        raise ValueError("from must be a sequence number: 1 or more")
    return int(value)
