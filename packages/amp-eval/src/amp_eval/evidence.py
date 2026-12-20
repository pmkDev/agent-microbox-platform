"""The CI evidence workflow's tooling (``.github/workflows/ci-evidence.yml``,
docs/ci-evidence.md): scenario (d) in full mode, with Claude through the key proxy.

``python -m amp_eval.evidence <command>``:

- ``budget [--ceiling-usd C] [--reserve-usd R] [--log FILE --until STOP] --state FILE --
  TRIP...`` reads the key proxy's log lines, from stdin or by following ``--log`` until
  the file ``--until`` exists, and prices every answered Messages call from its model and
  token counts (cache writes and reads included). When what the run has spent plus ``R``,
  the worst case of the calls that may still be in flight, reaches ``C``, at once when a
  call names a model without a price, and when the log follower reports that its stream
  ended (``{"event": "log_follow_ended"}``: later calls would go unseen), it runs ``TRIP``
  (``amp kill``: the key proxy refuses every call, the run is ended) once. It keeps
  counting afterwards, writes its state to ``FILE`` after every line, and exits 0 when its
  input ends, or 1 if ``TRIP`` failed.
- ``leak-check DIR [--secret-file F]...`` exits 1 when a file under ``DIR`` holds
  something shaped like an Anthropic key or the value of a secret file (a dummy value
  excepted), and names the file and the kind, never the value; 2 if ``DIR`` is missing.
- ``summary --outputs DIR --budget FILE --upstream claude|mock --out DIR`` writes
  ``summary.json``, ``summary.md`` and the recording's pages (``view/``) from the run's
  outputs (``amp run coding-task --outputs-dir``) and the budget's state.
- ``langfuse --summary FILE --key-proxy-log FILE --patch FILE`` sends the run to
  Langfuse Cloud as one trace with a generation per model call, when ``LANGFUSE_PUBLIC_KEY`` and
  ``LANGFUSE_SECRET_KEY`` are set (``LANGFUSE_BASE_URL`` optional, Langfuse Cloud EU by
  default); without them nothing is sent. It exits 0 either way and says what happened.

The watchdog is the run's trusted cost ceiling: it runs on the CI runner, outside the
box and the cluster, and reads what the key proxy, the only holder of the credential,
saw. Its limits are in docs/ci-evidence.md.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

import httpx2
from amp_common.keys import ANTHROPIC_KEY_SHAPE

from amp_eval.cost import PRICING, Price

DEFAULT_CEILING_USD = 1.0
#: Two calls in flight at Claude Haiku 5.5's worst case: 200,000 input tokens at the
#: long-context price and the 8192 output tokens scenario (d) allows per call.
DEFAULT_RESERVE_USD = 0.25
#: A cache write at the one-hour write price (the five-minute one is 1.25), a read at
#: a tenth of the input price.
CACHE_WRITE_FACTOR = 2.0
CACHE_READ_FACTOR = 0.1
MESSAGES_PATH = "/v1/messages"
#: Anything shaped like an Anthropic key (``sk-ant-api03-...``, ``sk-ant-oat01-...``).
KEY_SHAPE = re.compile(ANTHROPIC_KEY_SHAPE.encode())
DEFAULT_LANGFUSE_URL = "https://cloud.langfuse.com"
_EPSILON = 1e-12
_PER = 1_000_000
_TOKEN_FIELDS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)
_UPSTREAMS = {
    "claude": (
        "Claude (Anthropic's API) through the forwarder, the PII service and the key proxy, "
        "with a short-lived token from Workload Identity Federation"
    ),
    "mock": "the mock model through the forwarder, the PII service and the key proxy",
}


def _as_object(value: object) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def answered_call(line: str | Mapping[str, Any]) -> dict[str, Any] | None:
    """The key proxy's ``request`` line of an answered ``POST /v1/messages``, else None."""
    if isinstance(line, str):
        try:
            parsed: object = json.loads(line)
        except ValueError:
            return None
        record = _as_object(parsed)
    else:
        record = dict(line)
    if record is None or record.get("event") != "request":
        return None
    if record.get("path") != MESSAGES_PATH or record.get("status") != 200:
        return None
    return record


def _dearest() -> Price:
    return max(PRICING.values(), key=lambda p: (p.input_usd_per_mtok, p.output_usd_per_mtok))


def call_cost(price: Price, call: Mapping[str, Any]) -> float:
    """What one call costs at ``price``, cache writes and reads included."""
    plain, write, read, output = (_count(call.get(field)) for field in _TOKEN_FIELDS)
    rate_in, rate_out = price.input_usd_per_mtok, price.output_usd_per_mtok
    long = price.long_context
    if long is not None and plain + write + read > long.above_input_tokens:
        rate_in, rate_out = long.input_usd_per_mtok, long.output_usd_per_mtok
    return (
        plain * rate_in
        + write * rate_in * CACHE_WRITE_FACTOR
        + read * rate_in * CACHE_READ_FACTOR
        + output * rate_out
    ) / _PER


class Budget:
    """A run's model spend from the key proxy's log, and whether the run must stop."""

    def __init__(
        self,
        *,
        ceiling_usd: float = DEFAULT_CEILING_USD,
        reserve_usd: float = DEFAULT_RESERVE_USD,
        pricing: Mapping[str, Price] = PRICING,
    ) -> None:
        if ceiling_usd <= 0 or reserve_usd < 0:
            raise ValueError("the ceiling must be positive and the reserve not negative")
        self.ceiling_usd = ceiling_usd
        self.reserve_usd = reserve_usd
        self._pricing = dict(pricing)
        self.spent_usd = 0.0
        self.calls = 0
        self.calls_without_model = 0
        self.stop_reason: str | None = None
        self.trip_exit_code: int | None = None
        self._by_model: dict[str, dict[str, float]] = {}

    def add(self, line: str | Mapping[str, Any]) -> None:
        if isinstance(line, str) and _is_follow_end(line):
            self.stop_reason = self.stop_reason or "the key proxy's log ended"
            return
        call = answered_call(line)
        if call is None:
            return
        model = call.get("model")
        self.calls += 1
        if not isinstance(model, str):
            # Not named in the answer: priced as the dearest model with a price.
            self.calls_without_model += 1
            price, name = _dearest(), "(not named)"
        elif model in self._pricing:
            price, name = self._pricing[model], model
        else:
            # Its cost cannot be bounded: the run stops after this one call.
            price, name = _dearest(), model
            self.stop_reason = self.stop_reason or f"unpriced model {model}"
        cost = call_cost(price, call)
        self.spent_usd += cost
        entry = self._by_model.setdefault(
            name, {"calls": 0, **dict.fromkeys(_TOKEN_FIELDS, 0), "usd": 0.0}
        )
        entry["calls"] += 1
        for field in _TOKEN_FIELDS:
            entry[field] += _count(call.get(field))
        entry["usd"] += cost
        if self.spent_usd + self.reserve_usd >= self.ceiling_usd - _EPSILON:
            self.stop_reason = self.stop_reason or "ceiling"

    def state(self) -> dict[str, object]:
        return {
            "ceiling_usd": self.ceiling_usd,
            "reserve_usd": self.reserve_usd,
            "spent_usd": round(self.spent_usd, 6),
            "calls": self.calls,
            "calls_without_model": self.calls_without_model,
            "by_model": {
                name: {
                    **{key: int(value) for key, value in entry.items() if key != "usd"},
                    "usd": round(entry["usd"], 6),
                }
                for name, entry in sorted(self._by_model.items())
            },
            "stopped": self.stop_reason,
            "trip_exit_code": self.trip_exit_code,
        }


#: What the workflow's log follower appends when ``kubectl logs --follow`` ended early.
FOLLOW_ENDED = "log_follow_ended"


def _is_follow_end(line: str) -> bool:
    try:
        record = _as_object(json.loads(line))
    except ValueError:
        return False
    return record is not None and record.get("event") == FOLLOW_ENDED


def follow(log: Path, until: Path, *, poll_s: float = 0.5) -> Iterator[str]:
    """The lines of ``log`` as they are appended, until ``until`` exists and the file is
    read to its end. A missing ``log`` counts as empty."""
    position = 0
    pending = ""
    while True:
        stopping = until.exists()
        try:
            with log.open(encoding="utf-8", errors="replace") as file:
                file.seek(position)
                chunk = file.read()
                position = file.tell()
        except FileNotFoundError:
            chunk = ""
        pending += chunk
        *complete, pending = pending.split("\n")
        yield from complete
        if stopping:
            if pending:
                yield pending
            return
        if not chunk:
            time.sleep(poll_s)


def _write_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def watch(budget: Budget, lines: Iterable[str], *, state: Path, trip: Sequence[str]) -> int:
    """Count ``lines`` into ``budget``; run ``trip`` once when the run must stop."""
    _write_json(state, budget.state())
    for line in lines:
        before = (budget.calls, budget.stop_reason)
        budget.add(line)
        if budget.stop_reason is not None and budget.trip_exit_code is None:
            print(
                f"amp-evidence budget: stopping the run ({budget.stop_reason}, "
                f"${budget.spent_usd:.4f} of ${budget.ceiling_usd:.2f})",
                file=sys.stderr,
                flush=True,
            )
            budget.trip_exit_code = subprocess.run(list(trip), check=False).returncode  # noqa: S603
        if (budget.calls, budget.stop_reason) != before:
            _write_json(state, budget.state())
    _write_json(state, budget.state())
    return 1 if budget.trip_exit_code not in (None, 0) else 0


@dataclass(frozen=True)
class Leak:
    """A file that must not leave the runner, and why. Never holds the value."""

    path: str
    kind: str

    def __str__(self) -> str:
        return f"{self.path}: {self.kind}"


def find_leaks(directory: Path, *, secret_files: Sequence[Path] = ()) -> list[Leak]:
    """Every file under ``directory`` that holds a key-shaped value or a secret's value.

    A secret file's value counts unless it is empty or one of AMP's dummies
    (``dummy-...``), which are public by design."""
    secrets: list[bytes] = []
    for secret_file in secret_files:
        value = secret_file.read_bytes().strip() if secret_file.exists() else b""
        if value and not value.startswith(b"dummy-"):
            secrets.append(value)
    leaks: list[Leak] = []
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        content = path.read_bytes()
        name = path.relative_to(directory).as_posix()
        if any(secret in content for secret in secrets):
            leaks.append(Leak(name, "the credential"))
        elif KEY_SHAPE.search(content):
            leaks.append(Leak(name, "an Anthropic key"))
    return leaks


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return _as_object(json.loads(path.read_text(encoding="utf-8"))) or {}
    except (OSError, ValueError):
        return {}


def _read_events(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            event = _as_object(json.loads(line))
        except ValueError:
            continue
        if event is not None:
            events.append(event)
    return events


def summarize(
    *, outputs: Path, budget: Path, upstream: str, commit: str, workflow_run: str
) -> dict[str, Any]:
    """The evidence summary of one run from its outputs and the budget's state."""
    result = _read_json(outputs / "result.json")
    run = _read_json(outputs / "run.json")
    events = _read_events(outputs / "events.jsonl")
    try:
        patch = (outputs / "patch.diff").read_text(encoding="utf-8")
    except OSError:
        patch = ""
    spend = _read_json(budget)
    by_type = Counter(str(event.get("type")) for event in events)
    denials = sorted(
        {
            f"{event.get('kind')}:{event.get('destination')}"
            for event in events
            if event.get("type") == "denial"
        }
    )
    allowed = sorted(
        {str(event.get("destination")) for event in events if event.get("type") == "egress_allowed"}
    )
    added = [
        line for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")
    ]
    return {
        "evidence": "CI evidence of scenario (d), the coding task, in full mode",
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "scenario": result.get("scenario", "coding-task"),
        "agent": result.get("agent"),
        "upstream": upstream,
        "passed": result.get("passed") is True,
        "checks": result.get("checks", []),
        "run": run,
        "events": {
            "total": len(events),
            "by_type": dict(sorted(by_type.items())),
            "egress_allowed": allowed,
            "denials": denials,
        },
        "patch": {
            "files": re.findall(r"^\+\+\+ b/(.+)$", patch, flags=re.MULTILINE),
            "added_lines": len(added),
        },
        "model_calls": {
            "calls": spend.get("calls", 0),
            "spent_usd": spend.get("spent_usd", 0.0),
            "ceiling_usd": spend.get("ceiling_usd", DEFAULT_CEILING_USD),
            "reserve_usd": spend.get("reserve_usd", DEFAULT_RESERVE_USD),
            "stopped": spend.get("stopped"),
            "calls_without_model": spend.get("calls_without_model", 0),
            "by_model": spend.get("by_model", {}),
        },
        "commit": commit,
        "workflow_run": workflow_run,
    }


def _verdict(passed: object) -> str:
    return "passed" if passed is True else "failed"


def summary_markdown(summary: Mapping[str, Any]) -> str:
    run = cast(dict[str, Any], summary["run"])
    events = cast(dict[str, Any], summary["events"])
    patch = cast(dict[str, Any], summary["patch"])
    calls = cast(dict[str, Any], summary["model_calls"])
    lines = [
        "## CI evidence: scenario (d), the coding task, in full mode",
        "",
        f"**Result: {_verdict(summary['passed'])}.** Agent `{summary['agent'] or 'none'}`; "
        "upstream: "
        f"{_UPSTREAMS.get(str(summary['upstream']), str(summary['upstream']))}.",
        "",
        f"Run `{run.get('run_id', 'none')}`: status `{run.get('status', 'none')}`, "
        f"exit code `{run.get('exit_code', 'none')}`.",
        "",
        "| Check | Result |",
        "|---|---|",
    ]
    for check in cast(list[dict[str, Any]], summary["checks"]):
        lines.append(f"| {check.get('name')} | {_verdict(check.get('passed'))} |")
    denials = cast(list[str], events["denials"])
    lines += [
        "",
        f"Event file: {events['total']} records; allowed egress: "
        f"{', '.join(cast(list[str], events['egress_allowed'])) or 'none'}; "
        f"denials: {', '.join(denials) or 'none'}.",
        "",
        f"Patch: {', '.join(cast(list[str], patch['files'])) or 'none'}, "
        f"{patch['added_lines']} added lines.",
        "",
        f"Model calls: {calls['calls']}, ${calls['spent_usd']:.4f} of the "
        f"${calls['ceiling_usd']:.2f} ceiling, priced from the key proxy's log"
        + (f"; **stopped: {calls['stopped']}**." if calls["stopped"] else "."),
        "",
        "| Model | Calls | Input | Cache write | Cache read | Output | USD |",
        "|---|---|---|---|---|---|---|",
    ]
    for model, entry in cast(dict[str, dict[str, Any]], calls["by_model"]).items():
        lines.append(
            f"| {model} | {entry['calls']} | {entry['input_tokens']} | "
            f"{entry['cache_creation_input_tokens']} | {entry['cache_read_input_tokens']} | "
            f"{entry['output_tokens']} | {entry['usd']:.4f} |"
        )
    lines += ["", f"Commit `{summary['commit']}`; workflow run: {summary['workflow_run']}", ""]
    return "\n".join(lines)


_PATCH_LINES = 40


def view_pages(summary: Mapping[str, Any], patch: str) -> dict[str, str]:
    """The recording's pages: plain text the tape shows one after another."""
    run = cast(dict[str, Any], summary["run"])
    events = cast(dict[str, Any], summary["events"])
    calls = cast(dict[str, Any], summary["model_calls"])
    upstream = _UPSTREAMS.get(str(summary["upstream"]), str(summary["upstream"]))
    checks = [
        f"  {'PASSED' if check.get('passed') is True else 'FAILED'}  {check.get('name')}"
        for check in cast(list[dict[str, Any]], summary["checks"])
    ]
    page_run = "\n".join(
        [
            "AMP CI evidence: scenario (d), the coding task, in full mode (one microVM per run)",
            "",
            f"agent     {summary['agent'] or 'none'}",
            f"upstream  {upstream}",
            f"run       {run.get('run_id', 'none')}  status {run.get('status', 'none')}"
            f"  exit {run.get('exit_code', 'none')}",
            "",
            *checks,
            "",
            f"result: {'PASSED' if summary['passed'] else 'FAILED'}",
        ]
    )
    by_type = cast(dict[str, int], events["by_type"])
    page_events = "\n".join(
        [
            f"The run's event file (events.jsonl): {events['total']} records",
            "",
            *(f"  {count:4}  {kind}" for kind, count in by_type.items()),
            "",
            "allowed egress: " + (", ".join(cast(list[str], events["egress_allowed"])) or "none"),
            "denials:        " + (", ".join(cast(list[str], events["denials"])) or "none"),
        ]
    )
    text_py: list[str] = []
    inside = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            inside = line.endswith(" b/text.py")
        if inside:
            text_py.append(line)
    shown = text_py[:_PATCH_LINES] + (["..."] if len(text_py) > _PATCH_LINES else [])
    page_patch = "\n".join(
        ["The run's patch (patch.diff), text.py:", "", *(shown or ["(no change to text.py)"])]
    )
    page_cost = "\n".join(
        [
            "Model calls, as the key proxy (the only holder of the credential) logged them:",
            "",
            *(
                f"  {model}: {entry['calls']} calls, {entry['input_tokens']} input,"
                f" {entry['cache_creation_input_tokens']} cache write,"
                f" {entry['cache_read_input_tokens']} cache read,"
                f" {entry['output_tokens']} output tokens, ${entry['usd']:.4f}"
                for model, entry in cast(dict[str, dict[str, Any]], calls["by_model"]).items()
            ),
            "",
            f"spent ${calls['spent_usd']:.4f} of the ${calls['ceiling_usd']:.2f} ceiling"
            + (f"; stopped: {calls['stopped']}" if calls["stopped"] else ""),
        ]
    )
    return {
        "1-run.txt": page_run + "\n",
        "2-events.txt": page_events + "\n",
        "3-patch.txt": page_patch + "\n",
        "4-cost.txt": page_cost + "\n",
    }


def langfuse_batch(
    summary: Mapping[str, Any], calls: Sequence[Mapping[str, Any]], *, prompt: str, patch: str
) -> list[dict[str, Any]]:
    """One trace for the run and one generation per answered model call, for Langfuse's
    ingestion API. Token counts and cost only: the key proxy never sees content."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    run = cast(dict[str, Any], summary["run"])
    trace_id = str(uuid.uuid4())
    metadata = {
        "run_id": run.get("run_id"),
        "agent": summary["agent"],
        "upstream": summary["upstream"],
        "passed": summary["passed"],
        "checks": {
            str(check.get("name")): check.get("passed") is True
            for check in cast(list[dict[str, Any]], summary["checks"])
        },
        "denials": cast(dict[str, Any], summary["events"])["denials"],
        "spent_usd": cast(dict[str, Any], summary["model_calls"])["spent_usd"],
        "commit": summary["commit"],
        "workflow_run": summary["workflow_run"],
    }
    batch: list[dict[str, Any]] = [
        {
            "id": str(uuid.uuid4()),
            "timestamp": now,
            "type": "trace-create",
            "body": {
                "id": trace_id,
                "name": f"ci-evidence {summary['scenario']}",
                "timestamp": now,
                "input": prompt,
                "output": patch,
                "metadata": metadata,
                "tags": ["ci-evidence", str(summary["upstream"])],
            },
        }
    ]
    for call in calls:
        model = call.get("model")
        price = PRICING.get(model, _dearest()) if isinstance(model, str) else _dearest()
        batch.append(
            {
                "id": str(uuid.uuid4()),
                "timestamp": now,
                "type": "generation-create",
                "body": {
                    "id": str(uuid.uuid4()),
                    "traceId": trace_id,
                    "name": "model call",
                    "startTime": now,
                    "model": model,
                    "usageDetails": {
                        "input": _count(call.get("input_tokens")),
                        "output": _count(call.get("output_tokens")),
                        "cache_read_input_tokens": _count(call.get("cache_read_input_tokens")),
                        "cache_creation_input_tokens": _count(
                            call.get("cache_creation_input_tokens")
                        ),
                    },
                    "costDetails": {"total": round(call_cost(price, call), 6)},
                },
            }
        )
    return batch


def send_to_langfuse(
    batch: Sequence[Mapping[str, Any]], *, env: Mapping[str, str], http: httpx2.Client
) -> str:
    """Send ``batch`` with the keys in ``env``; ``not configured`` without them."""
    public, secret = env.get("LANGFUSE_PUBLIC_KEY", ""), env.get("LANGFUSE_SECRET_KEY", "")
    if not public or not secret:
        return "not configured"
    base = (env.get("LANGFUSE_BASE_URL") or DEFAULT_LANGFUSE_URL).rstrip("/")
    try:
        response = http.post(
            f"{base}/api/public/ingestion",
            json={"batch": list(batch)},
            auth=httpx2.BasicAuth(public, secret),
        )
    except httpx2.HTTPError as problem:
        return f"failed ({type(problem).__name__})"
    if response.status_code not in (200, 207):
        return f"failed ({response.status_code})"
    try:
        errors: object = (_as_object(response.json()) or {}).get("errors")
    except ValueError:
        errors = None
    if isinstance(errors, list) and errors:
        refused = len(cast(list[object], errors))
        return f"failed ({refused} of {len(batch)} events refused)"
    return "sent"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m amp_eval.evidence")
    commands = parser.add_subparsers(dest="command", required=True)
    budget = commands.add_parser("budget", help="price the key proxy's log; stop the run")
    budget.add_argument("--ceiling-usd", type=float, default=DEFAULT_CEILING_USD)
    budget.add_argument("--reserve-usd", type=float, default=DEFAULT_RESERVE_USD)
    budget.add_argument("--state", type=Path, required=True)
    budget.add_argument("--log", type=Path, help="follow this file instead of stdin")
    budget.add_argument("--until", type=Path, help="with --log: stop once this file exists")
    budget.add_argument("trip", nargs=argparse.REMAINDER, help="-- the command that stops it")
    leaks = commands.add_parser("leak-check", help="refuse artefacts that hold a key")
    leaks.add_argument("directory", type=Path)
    leaks.add_argument("--secret-file", type=Path, action="append", default=[])
    summary = commands.add_parser("summary", help="the summary and the recording's pages")
    summary.add_argument("--outputs", type=Path, required=True)
    summary.add_argument("--budget", type=Path, required=True)
    summary.add_argument("--upstream", choices=sorted(_UPSTREAMS), required=True)
    summary.add_argument("--out", type=Path, required=True)
    summary.add_argument("--commit", default="")
    summary.add_argument("--workflow-run", default="")
    langfuse = commands.add_parser("langfuse", help="send the run to Langfuse, if configured")
    langfuse.add_argument("--summary", type=Path, required=True)
    langfuse.add_argument("--key-proxy-log", type=Path, required=True)
    langfuse.add_argument("--patch", type=Path, required=True)
    return parser


def main(argv: Sequence[str], *, stdin: TextIO = sys.stdin) -> int:
    args = _parser().parse_args(argv)
    if args.command == "budget":
        trip = list(cast(list[str], args.trip))
        if trip[:1] == ["--"]:
            trip = trip[1:]
        if not trip:
            print("amp-evidence budget: no command to stop the run with", file=sys.stderr)
            return 2
        budget = Budget(ceiling_usd=args.ceiling_usd, reserve_usd=args.reserve_usd)
        if (args.log is None) != (args.until is None):
            print("amp-evidence budget: --log and --until go together", file=sys.stderr)
            return 2
        lines = stdin if args.log is None else follow(args.log, args.until)
        return watch(budget, lines, state=args.state, trip=trip)
    if args.command == "leak-check":
        directory = cast(Path, args.directory)
        if not directory.is_dir():
            print(f"amp-evidence leak-check: no directory {directory}", file=sys.stderr)
            return 2
        found = find_leaks(directory, secret_files=cast(list[Path], args.secret_file))
        for leak in found:
            print(f"amp-evidence leak-check: {leak}")
        return 1 if found else 0
    if args.command == "summary":
        outputs, out = cast(Path, args.outputs), cast(Path, args.out)
        document = summarize(
            outputs=outputs,
            budget=args.budget,
            upstream=args.upstream,
            commit=args.commit,
            workflow_run=args.workflow_run,
        )
        try:
            patch = (outputs / "patch.diff").read_text(encoding="utf-8")
        except OSError:
            patch = ""
        (out / "view").mkdir(parents=True, exist_ok=True)
        (out / "summary.json").write_text(json.dumps(document, indent=2) + "\n")
        (out / "summary.md").write_text(summary_markdown(document))
        for name, page in view_pages(document, patch).items():
            (out / "view" / name).write_text(page)
        return 0
    document = _read_json(args.summary)
    run = cast(dict[str, Any], document.get("run", {}))
    try:
        log = cast(Path, args.key_proxy_log).read_text(encoding="utf-8").splitlines()
    except OSError:
        log = []
    calls = [call for call in map(answered_call, log) if call is not None]
    patch_file = cast(Path, args.patch)
    patch = patch_file.read_text(encoding="utf-8") if patch_file.exists() else ""
    batch = langfuse_batch(document, calls, prompt=str(run.get("task", "")), patch=patch)
    with httpx2.Client(timeout=30.0) as http:
        outcome = send_to_langfuse(batch, env=os.environ, http=http)
    if outcome.startswith("failed"):
        print(f"::warning title=Langfuse trace not sent::{outcome}")
    else:
        print(f"langfuse: {outcome}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
