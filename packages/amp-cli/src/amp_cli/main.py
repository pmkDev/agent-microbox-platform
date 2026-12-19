"""The ``amp`` command line, a thin client of the sandbox service API.

::

    amp [--url URL] run --agent NAME --workspace REPO --base COMMIT --task CMD [--no-wait]
    amp [--url URL] runs
    amp [--url URL] kill
    amp eval <dataset> [options]

``amp eval`` runs an eval locally and compares it with its committed baseline; it is
:mod:`amp_eval.cli` (the ``amp-eval`` package, extra ``eval``) and needs no service.
The service is cluster-internal; ``--url`` (or ``AMP_SANDBOX_URL``) points at its
port-forward, by default ``http://127.0.0.1:8080``. ``amp run`` waits for the run
and exits with its agent-microbox exit code (a killed run exits 1, like
``internal_error``); with ``--no-wait`` it exits 0 once the run is accepted. A
refused request exits 2, an unreachable service 1.
"""

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from typing import TextIO, cast

import httpx2

DEFAULT_URL = "http://127.0.0.1:8080"
_POLL_INTERVAL_S = 0.2
_EXIT_REFUSED = 2
_EXIT_UNREACHABLE = 1
_EXIT_KILLED = 1


class _RefusedError(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amp", description="Start, list and kill runs through the sandbox service."
    )
    parser.add_argument("--url", default=os.environ.get("AMP_SANDBOX_URL", DEFAULT_URL))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="start a run and wait for it")
    run.add_argument("--agent", required=True, help="name of a deployed agent definition")
    run.add_argument("--workspace", required=True, help="workspace repository URL")
    run.add_argument("--base", required=True, help="base commit (full hex id)")
    run.add_argument("--task", required=True, help="the task the agent runs")
    run.add_argument("--no-wait", action="store_true", help="return once the run is accepted")
    run.add_argument("--timeout", type=float, default=3600.0, help="seconds to wait")
    commands.add_parser("runs", help="list runs")
    commands.add_parser("kill", help="end every run and destroy every sandbox")
    evaluate = commands.add_parser(
        "eval", help="run an eval against its committed baseline", add_help=False
    )
    evaluate.add_argument("arguments", nargs=argparse.REMAINDER, help="see amp eval --help")
    return parser


def main(
    argv: Sequence[str],
    *,
    client: httpx2.Client | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    parser = _parser()
    # argparse hands a leading option after "eval" (amp eval --help) to no one; take it here.
    args, unknown = parser.parse_known_args(argv)
    if args.command == "eval":
        return _eval([*unknown, *cast(list[str], args.arguments)], out, err)
    if unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    own_client = client is None
    http = client if client is not None else httpx2.Client(base_url=args.url, timeout=30.0)
    try:
        if args.command == "run":
            return _run(http, args, out)
        if args.command == "runs":
            return _runs(http, out)
        return _kill(http, out)
    except _RefusedError as refused:
        print(f"amp: {refused}", file=err)
        return _EXIT_REFUSED
    except httpx2.TransportError as error:
        print(f"amp: cannot reach the sandbox service at {args.url}: {error}", file=err)
        return _EXIT_UNREACHABLE
    finally:
        if own_client:
            http.close()


def entrypoint() -> None:
    sys.exit(main(sys.argv[1:]))


def _eval(argv: list[str], out: TextIO, err: TextIO) -> int:
    try:  # imported here: it loads Presidio and spaCy, which the run commands do not need
        from amp_eval.cli import main as eval_main
    except ImportError:
        print("amp: amp eval needs the amp-eval package (install amp-cli[eval])", file=err)
        return _EXIT_REFUSED
    return eval_main(argv, out=out, err=err)


def _json(response: httpx2.Response) -> object:
    if response.status_code >= 400:
        try:
            message = cast(dict[str, object], response.json()).get("error", response.text)
        except (ValueError, AttributeError):
            message = response.text
        raise _RefusedError(f"the sandbox service refused ({response.status_code}): {message}")
    return response.json()


def _run(http: httpx2.Client, args: argparse.Namespace, out: TextIO) -> int:
    body = {
        "agent": args.agent,
        "workspace_repository": args.workspace,
        "base_commit": args.base,
        "task": args.task,
    }
    accepted = cast(dict[str, object], _json(http.post("/runs", json=body)))
    if args.no_wait:
        print(json.dumps(accepted), file=out)
        return 0
    run_id = str(accepted["run_id"])
    deadline = time.monotonic() + cast(float, args.timeout)
    run = accepted
    while run["status"] == "running":
        if time.monotonic() > deadline:
            raise _RefusedError(f"run {run_id} still running after {args.timeout}s")
        time.sleep(_POLL_INTERVAL_S)
        run = cast(dict[str, object], _json(http.get(f"/runs/{run_id}")))
    print(json.dumps(run), file=out)
    if run["status"] == "killed":
        return _EXIT_KILLED
    exit_code = run["exit_code"]
    return exit_code if isinstance(exit_code, int) else _EXIT_KILLED


def _runs(http: httpx2.Client, out: TextIO) -> int:
    runs = cast(list[dict[str, object]], _json(http.get("/runs")))
    for run in runs:
        print(f"{run['run_id']}  {run['status']}  {run['agent']}  {run['task']!r}", file=out)
    return 0


def _kill(http: httpx2.Client, out: TextIO) -> int:
    result = cast(dict[str, object], _json(http.post("/kill")))
    killed = cast(list[str], result["killed_runs"])
    print(
        f"killed {len(killed)} run(s), destroyed {result['destroyed_sandboxes']} sandbox(es)",
        file=out,
    )
    return 0
