"""Large outputs go after a time, small facts stay (``docs/sandbox-service.md``, What stays of a
run): a run's patch, its run log and what its checks printed are deleted once the run is older
than the operator keeps them. Deletion is final, so this module names the files it deletes, and
everything else stays: the summary, the checks' results, the factory state, AMP's metadata, and
the event file, from which the exporter computes its counters and drift baselines.

A run's age is in its id, the second it was accepted, so it needs no other record: a run counts
the same if its service crashed or was an older version. Whether a run goes on is not decided
here, and not by what is stored about it: only the service that runs it knows (:class:`Cleanup`).
"""

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from amp_common.ids import RUN_ID, started_at

from amp_sandbox_service.storage import ObjectStore

_LOG = logging.getLogger(__name__)

RUNS = "runs"
#: The files with large outputs. Who stores them takes their names from here, so that a new name
#: is also deleted.
PATCH_FILE = "patch.diff"
LOG_FILE = "log.jsonl"
CHECKS_FILE = "checks.jsonl"
#: What is deleted as a file of its own, by the output's name. What the checks printed stands in
#: one file with their results, which stay.
_LARGE = {"patch": PATCH_FILE, "log": LOG_FILE}
_CHECK_OUTPUT = "check_output"
#: The record of a removal, beside the outputs that stay.
_RECORD = "removed.json"
#: The version of that record. Only this service reads it.
_RECORD_VERSION = 1
#: How often a service looks for runs that have become too old.
CLEANUP_INTERVAL_S = 60 * 60.0


@dataclass(frozen=True)
class Removal:
    """What was removed of a run, and when."""

    at: str
    outputs: frozenset[str]


def find_removal(store: ObjectStore, run_id: str) -> Removal | None:
    """The removal of a stored run's large outputs; None when they were not removed."""
    if RUN_ID.fullmatch(run_id) is None:
        return None
    try:
        record: Any = json.loads(store.get(f"{RUNS}/{run_id}/{_RECORD}"))
        if record["amp_outputs_removed"] != _RECORD_VERSION:
            return None
        return Removal(str(record["removed_at"]), frozenset(map(str, record["outputs"])))
    except (KeyError, ValueError, TypeError):
        return None


def remove_large_outputs(store: ObjectStore, run_id: str, say: Callable[[Removal], None]) -> None:
    """Delete the large outputs of the run ``run_id``, which has ended. ``say`` is told what
    goes before the first of it does, and only when there is something.

    The removal is recorded first. If the service dies in between, the next cleanup finds the
    record and deletes the rest, so no output is ever gone without a word. What a service was
    writing when it was killed never was an output, so it goes first and without a record."""
    folder = f"{RUNS}/{run_id}"
    store.delete_unfinished(folder)
    stored = store.objects(folder)
    earlier = find_removal(store, run_id) if _RECORD in stored else None
    at = earlier.at if earlier else _now()
    checks = _without_output(store, run_id, at) if CHECKS_FILE in stored else None
    files = {output: name for output, name in _LARGE.items() if name in stored}
    removal = Removal(
        at,
        (earlier.outputs if earlier else frozenset[str]())
        | files.keys()
        | ({_CHECK_OUTPUT} if checks is not None else set[str]()),
    )
    if not removal.outputs:
        return
    if removal != earlier:
        record = {
            "amp_outputs_removed": _RECORD_VERSION,
            "run_id": run_id,
            "removed_at": at,
            "outputs": sorted(removal.outputs),
        }
        store.put(f"{folder}/{_RECORD}", json.dumps(record).encode())
    say(removal)
    # The files first: on a full disk that makes the room for the checks.
    for name in files.values():
        store.delete(f"{folder}/{name}")
    if checks is not None:
        store.put(f"{folder}/{CHECKS_FILE}", checks)


def _without_output(store: ObjectStore, run_id: str, at: str) -> bytes | None:
    """The run's checks without what they printed; None when that is nothing."""
    entries: list[dict[str, Any]] = []
    printed = False
    try:
        for line in store.get(f"{RUNS}/{run_id}/{CHECKS_FILE}").splitlines():
            entry = cast(dict[str, Any], json.loads(line))
            if output := entry["output"]:
                size = len(output.encode(errors="replace"))
                omitted = entry["omitted_bytes"] + size
                entry |= {"output": "", "omitted_bytes": omitted, "output_removed_at": at}
                printed = True
            entries.append(entry)
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError) as error:
        # Its results could not be kept, so it stays as it is.
        _LOG.warning("run %s: cannot read its checks: %r", run_id, error)
        return None
    if not printed:
        return None
    return b"".join(json.dumps(entry).encode() + b"\n" for entry in entries)


class Cleanup:
    """Looks through the stored runs, at once and then every ``interval_s``, on a thread of
    its own, and has ``remove`` called for each one that is older than ``keep``. ``remove``
    answers whether it is done with the run: False while the run goes on."""

    def __init__(
        self,
        store: ObjectStore,
        keep: timedelta,
        remove: Callable[[str], bool],
        interval_s: float = CLEANUP_INTERVAL_S,
    ) -> None:
        self._store = store
        self._keep = keep
        self._remove = remove
        self._interval_s = interval_s
        self._done: set[str] = set()
        self._ended = threading.Event()
        self._thread = threading.Thread(target=self._run, name="amp-cleanup", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def end(self) -> None:
        """Returns once nothing is deleted any more."""
        self._ended.set()
        self._thread.join()

    def _run(self) -> None:
        while True:
            try:
                self._look()
            except Exception as error:
                _LOG.warning("cannot look for old runs: %r", error)
            if self._ended.wait(self._interval_s):
                return

    def _look(self) -> None:
        for run_id in sorted(self._store.folders(RUNS) - self._done):
            if self._ended.is_set():
                return
            if not _is_older(run_id, self._keep):
                continue
            try:
                if self._remove(run_id):
                    self._done.add(run_id)
            except Exception as error:
                # The next look tries again.
                _LOG.warning("run %s: cannot remove its large outputs: %r", run_id, error)


def _is_older(run_id: str, keep: timedelta) -> bool:
    """Whether ``run_id`` is a run's that was accepted longer ago than ``keep``. Anything else
    never is."""
    accepted = started_at(run_id)
    return accepted is not None and datetime.now(UTC) - accepted > keep


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
