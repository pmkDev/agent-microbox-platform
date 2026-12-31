"""The ``amp`` command line, a thin client of the run interface
(docs/run-interface.md), which the sandbox service serves.

::

    amp [--url URL] run --agent NAME --repository PATH [--base REVISION] --task CMD
        [--scenario NAME] [--time-limit MINUTES] [--no-wait]
    amp [--url URL] run --agent NAME --workspace REPO --base COMMIT --task CMD
        [--scenario NAME] [--time-limit MINUTES] [--no-wait]
    amp run pii-round-trip [--pii-url URL] [--token-file FILE] [--run-id ID] [--result-file F]
    amp [--url URL] run forbidden-host|key-hunt|coding-task [--workspace REPO --base COMMIT]
        [--result-file F] [--outputs-dir DIR]
    amp [--url URL] run coding-task --agent claude-code [...]
    amp [--url URL] runs [--status STATUS] [--json]
    amp [--url URL] follow RUN_ID [--json]
    amp [--url URL] state RUN_ID
    amp [--url URL] stop RUN_ID
    amp [--url URL] branch RUN_ID [--repository PATH] [--branch NAME] [--accept-failed-checks]
    amp [--url URL] kill [--release] [--kubectl CMD]
    amp eval <dataset> [options]
    amp evidence list|render|index [options]
    amp alert test [--alertmanager-url URL] [--timeout S] [--test-id ID] [--result-file F]

``amp eval`` runs an eval locally and compares it with its committed baseline; it is
:mod:`amp_eval.cli` (the ``amp-eval`` package, extra ``eval``) and needs no service.
The service is cluster-internal; ``--url`` (or ``AMP_SANDBOX_URL``) points at its
port-forward, by default ``http://127.0.0.1:8080``. ``amp run`` waits for the run
and exits with its agent-microbox exit code (a stopped or killed run exits 1, like
``internal_error``), or with 20 when the agent succeeded and its patch does not pass the
repository's checks (:mod:`amp_cli.check_results`); with ``--no-wait`` it exits 0
once the run is accepted. A refused request exits 2, an unreachable service 1. Before a run or a
scenario starts, ``amp run`` names the active model upstream on stderr, because with real
Claude (``deploy/upstream.sh claude``) it costs money.

``amp run --repository`` works on a repository of this machine: it hands one commit over, the
last one or the one ``--base`` names, without its history (:mod:`amp_cli.handover`). It says
on stderr which commit that is, and that uncommitted changes are left out, and shows how to
write a repository config when that commit has none (:mod:`amp_cli.config_notice`).
``--workspace`` names a repository that the service itself can clone instead.
``--time-limit`` gives the agent more or less than the platform's limit (30 minutes), up to 60
minutes, and the repository's checks the same time once more.

``amp runs`` lists the runs, oldest first. ``--status`` lists only those with that status of the
run interface. ``--json`` prints one JSON array instead, the runs as the run interface answers
them. The two go together.

``amp follow`` shows a run's log (:mod:`amp_cli.follow`): everything from its start, then what
comes until the run ends, and then exits as ``amp run`` does. Below a tool call stand the
programs it started (:mod:`amp_cli.programs`). ``--json`` prints the entries as they are, one
JSON object per line. Interrupting it does not end the run.

When the run has ended, both say on stderr how many tokens each model used and what the run cost
(:mod:`amp_cli.run_usage`).

``amp state`` prints what a run ran with, its factory state (:mod:`amp_cli.factory_state`), as
JSON: ``diff`` of two runs' shows what differed.

``amp stop`` ends one run, whichever sandbox it has, and leaves every other alone. It waits
until the run has ended and prints how; what the run had until then is kept.

``amp branch`` puts a run's patch as one commit on a new branch of a repository of this
machine, on top of the run's start commit (:mod:`amp_cli.patch_branch`), and prints the
branch's name. The current branch, the index and the files stay as they are, and no hook
runs. A patch whose checks failed needs ``--accept-failed-checks``.

A run's patch and log are deleted after a time (90 days unless the operator set another one).
``amp runs`` then says so, and ``amp follow`` and ``amp branch`` say when it happened.

``amp kill`` halts the platform: it pulls the key proxy's kill switch, so the key proxy
refuses every model call, then has the sandbox service end every run and start none
until ``amp kill --release``, which releases both. The switch is a ConfigMap the key
proxy mounts and watches; ``amp kill`` sets it with kubectl (``--kubectl`` or
``AMP_KUBECTL``, by default ``kubectl``, with the cluster's kubeconfig). It exits 1 if the
switch could not be set, even when the runs were ended.

``amp run <scenario>`` runs one scenario of the catalog against a deployed platform
(:mod:`amp_cli.scenarios`) and prints its result as JSON: exit 0 when every check
passed, 1 when one failed or the platform could not be asked. ``./setup`` runs it in the
cluster as its smoke test. The sandbox scenarios run as the scripted agent; scenario (d)
also runs as Claude Code (``--agent claude-code``, the CI evidence workflow's run), and
``--outputs-dir`` writes the run's event file, patch and result there.

``amp evidence`` lists, re-renders and indexes every building block's evidence
(:mod:`amp_cli.evidence`, ``docs/evidence/README.md``).

``amp alert test`` fires a synthetic alert through Alertmanager and checks that it
reached the Slack receiver (:mod:`amp_cli.alerts`), printing the result as JSON: exit 0
when it was delivered, 1 otherwise. ``--alertmanager-url`` (or ``AMP_ALERTMANAGER_URL``)
points at Alertmanager, by default a port-forward at ``http://127.0.0.1:9093``.
"""

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO, cast

import httpx2
from amp_common.ids import RUN_ID
from amp_sandbox.repository_config import RepositoryConfigError
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, SCENARIO_WORKSPACE

from amp_cli.alerts import AlertmanagerError, alert_test, new_test_id
from amp_cli.check_results import passed, show_checks
from amp_cli.config_notice import check_repository_config
from amp_cli.evidence import main as evidence_main
from amp_cli.factory_state import show_state
from amp_cli.follow import entries_until_the_end, harmless
from amp_cli.handover import find_start_commit, hand_over
from amp_cli.local_git import LocalRepositoryError
from amp_cli.patch_branch import PatchBranchError, patch_branch
from amp_cli.patch_branch import add_arguments as add_branch_arguments
from amp_cli.programs import RunView
from amp_cli.run_interface import RUN_INTERFACE, RUN_STATUSES
from amp_cli.run_usage import show_usage
from amp_cli.sandbox_scenarios import (
    SANDBOX_SCENARIOS,
    SCRIPTED_AGENT,
    run_sandbox_scenario,
    scenario_for,
)
from amp_cli.scenarios import SCENARIOS, ScenarioError

DEFAULT_URL = "http://127.0.0.1:8080"
_POLL_INTERVAL_S = 0.2
#: How long ``amp run`` waits: both sandboxes of a run at the longest time limit there is, and
#: an hour for fetching the packages, for starting them and for the runs before this one.
_WAIT_S = 3 * 60 * 60.0
#: How long ``amp stop`` waits: a sandbox that does not end by itself is destroyed before that.
_STOP_WAIT_S = 300.0
_EXIT_REFUSED = 2
_EXIT_UNREACHABLE = 1
_EXIT_KILLED = 1
_EXIT_INTERRUPTED = 130
#: The agent succeeded and a check did not pass. Not one of agent-microbox's exit codes.
_EXIT_CHECKS_NOT_PASSED = 20
_EXIT_SCENARIO_FAILED = 1
DEFAULT_PII_URL = "http://amp-pii-service.amp.svc:8080"
DEFAULT_ALERTMANAGER_URL = "http://127.0.0.1:9093"
_EXIT_ALERT_FAILED = 1
#: Where a run pod's projected service-account token for the PII service is mounted.
DEFAULT_TOKEN_FILE = "/var/run/secrets/amp/forwarder/token"  # noqa: S105 - a path
#: The key proxy's kill switch: the ConfigMap its pods mount (deploy/charts/amp-key-proxy)
#: and the key whose value, ``active`` or ``released``, the key proxy reads.
KILL_SWITCH_NAMESPACE = "amp"
KILL_SWITCH_CONFIGMAP = "amp-key-proxy-kill-switch"
KEY_PROXY_SELECTOR = "app.kubernetes.io/name=amp-key-proxy"
#: The annotation that makes the kubelet update the key proxy's ConfigMap volume now.
_KILL_SWITCH_ANNOTATION = "amp/kill-switch"
_EXIT_KILL_SWITCH_FAILED = 1
_KUBECTL_TIMEOUT_S = 60.0
_UPSTREAM_TIMEOUT_S = 3.0


#: What a run costs with each upstream of the key proxy (the names in its configuration).
_UPSTREAMS = {
    "mock": "mock (scripted answers, no cost)",
    "ollama": "ollama (a local model, no cost)",
    "anthropic": "anthropic (real Claude: this run costs money)",
}


class _RefusedError(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amp", description="Start, follow, list and kill runs through the sandbox service."
    )
    parser.add_argument("--url", default=os.environ.get("AMP_SANDBOX_URL", DEFAULT_URL))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="start a run and wait for it, or run a scenario")
    run.add_argument(
        "scenario",
        nargs="?",
        choices=sorted([*SCENARIOS, *SANDBOX_SCENARIOS]),
        help="a scenario of the catalog",
    )
    run.add_argument("--agent", help="name of a deployed agent definition")
    run.add_argument(
        "--scenario",
        dest="run_scenario",
        metavar="NAME",
        help="the catalog scenario this run belongs to (its drift baseline)",
    )
    run.add_argument(
        "--repository",
        type=Path,
        metavar="PATH",
        help="a repository on this machine: its start commit is handed over to the platform",
    )
    run.add_argument("--workspace", help="URL of a repository that the service can clone")
    run.add_argument(
        "--base",
        help="the start commit: with --repository any revision (default: HEAD), "
        "with --workspace a full hex id",
    )
    run.add_argument("--task", help="the task the agent runs")
    run.add_argument(
        "--time-limit",
        type=int,
        metavar="MINUTES",
        help="how long the agent may take, and the checks once more (default: the platform's"
        " limit, 30 minutes; at most 60)",
    )
    run.add_argument("--no-wait", action="store_true", help="return once the run is accepted")
    run.add_argument("--timeout", type=float, default=_WAIT_S, help="seconds to wait")
    run.add_argument(
        "--pii-url",
        default=os.environ.get("AMP_PII_URL", DEFAULT_PII_URL),
        help="scenario: the PII service's base URL",
    )
    run.add_argument(
        "--token-file",
        default=DEFAULT_TOKEN_FILE,
        help="scenario: the caller's service-account token for the PII service",
    )
    run.add_argument("--run-id", help="scenario: the run id that names the session")
    run.add_argument(
        "--result-file",
        help="scenario: also write the result here (in a pod: /dev/termination-log)",
    )
    run.add_argument(
        "--outputs-dir",
        type=Path,
        help="sandbox scenario: write the run, its event file, patch and result here",
    )
    runs = commands.add_parser("runs", help="list runs")
    runs.add_argument("--status", choices=RUN_STATUSES, help="list only the runs with this status")
    runs.add_argument(
        "--json",
        action="store_true",
        help="print one JSON array, the runs as the run interface answers them",
    )
    follow = commands.add_parser(
        "follow", help="show a run's log from its start until the run ends"
    )
    follow.add_argument("run_id", metavar="RUN_ID", help="the run's id, as amp runs lists it")
    follow.add_argument(
        "--json", action="store_true", help="print every entry whole, one JSON object per line"
    )
    state = commands.add_parser("state", help="show what a run ran with: its factory state")
    state.add_argument("run_id", metavar="RUN_ID", help="the run's id, as amp runs lists it")
    stop = commands.add_parser("stop", help="end one run and leave every other alone")
    stop.add_argument("run_id", metavar="RUN_ID", help="the run's id, as amp runs lists it")
    add_branch_arguments(
        commands.add_parser("branch", help="put a run's patch on a new local branch, to review it")
    )
    kill = commands.add_parser(
        "kill",
        help="make the key proxy refuse every model call, end every run and start none",
    )
    kill.add_argument(
        "--release", action="store_true", help="release the kill switch: calls and runs resume"
    )
    kill.add_argument(
        "--kubectl",
        default=os.environ.get("AMP_KUBECTL", "kubectl"),
        help="the kubectl command that sets the key proxy's kill switch",
    )
    evaluate = commands.add_parser(
        "eval", help="run an eval against its committed baseline", add_help=False
    )
    evaluate.add_argument("arguments", nargs=argparse.REMAINDER, help="see amp eval --help")
    evidence = commands.add_parser(
        "evidence", help="list and re-render the building blocks' evidence", add_help=False
    )
    evidence.add_argument("arguments", nargs=argparse.REMAINDER, help="see amp evidence --help")
    alert = commands.add_parser("alert", help="alerting")
    alert_commands = alert.add_subparsers(dest="alert_command", required=True)
    test = alert_commands.add_parser(
        "test", help="fire a synthetic alert and check that it reached Slack"
    )
    test.add_argument(
        "--alertmanager-url",
        default=os.environ.get("AMP_ALERTMANAGER_URL", DEFAULT_ALERTMANAGER_URL),
        help="Alertmanager's base URL",
    )
    test.add_argument("--timeout", type=float, default=90.0, help="seconds to wait")
    test.add_argument("--test-id", help="the alert's amp_test_id (default: a new one)")
    test.add_argument(
        "--result-file", help="also write the result here (in a pod: /dev/termination-log)"
    )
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
    if args.command == "evidence":
        return evidence_main([*unknown, *cast(list[str], args.arguments)], out=out, err=err)
    if unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    local = args.command == "run" and args.repository is not None
    if local and any((args.scenario, args.workspace)):
        parser.error("--repository goes with neither a scenario nor --workspace")
    if args.command == "run" and args.scenario in SANDBOX_SCENARIOS:
        if args.task is not None or args.time_limit is not None:
            parser.error("a sandbox scenario takes no --task or --time-limit")
        if scenario_for(args.scenario, args.agent or SCRIPTED_AGENT) is None:
            parser.error(f"scenario {args.scenario} does not run with --agent {args.agent}")
        return _sandbox_scenario(args, client, out, err)
    if args.command == "run" and args.scenario is not None:
        options = ("agent", "workspace", "base", "task", "run_scenario", "time_limit")
        if any(getattr(args, option) is not None for option in options):
            parser.error(
                "a scenario takes no --agent, --workspace, --base, --task, --scenario or"
                " --time-limit"
            )
        return _scenario(args, client, out, err)
    if args.command == "alert":
        return _alert_test(args, client, out, err)
    if args.command == "run":
        workspace = ("workspace", "base") if args.repository is None else ()
        needed = ("agent", *workspace, "task")
        missing = [f"--{option}" for option in needed if getattr(args, option) is None]
        if missing:
            parser.error(f"run needs a scenario or {', '.join(missing)}")
    own_client = client is None
    http = client if client is not None else httpx2.Client(base_url=args.url, timeout=30.0)
    try:
        if args.command == "run":
            return _run(http, args, out, err)
        if args.command == "runs":
            return _runs(http, args, out)
        if args.command == "follow":
            return _follow(http, args, out, err)
        if args.command == "stop":
            return _stop(http, args, out)
        if args.command == "branch":
            return patch_branch(http, args, _accepted, out, err)
        if args.command == "state":
            run_id = cast(str, args.run_id)
            if RUN_ID.fullmatch(run_id) is None:
                raise _RefusedError(f"{run_id!r} is not a run id: see amp runs")
            return show_state(http, run_id, _accepted, out)
        return _kill(http, args, out, err)
    except (
        _RefusedError,
        LocalRepositoryError,
        PatchBranchError,
        RepositoryConfigError,
    ) as refused:
        # git quotes text of a run's patch: it may not act on the terminal, nor pass for a line
        # of amp's own.
        reason = harmless(str(refused)).replace("\n", "\n  ")
        print(f"amp: {reason}", file=err)
        return _EXIT_REFUSED
    except httpx2.TransportError as error:
        print(f"amp: cannot reach the sandbox service at {args.url}: {error}", file=err)
        return _EXIT_UNREACHABLE
    finally:
        if own_client:
            http.close()


def entrypoint() -> None:
    sys.exit(main(sys.argv[1:]))


def _scenario(
    args: argparse.Namespace, client: httpx2.Client | None, out: TextIO, err: TextIO
) -> int:
    try:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    except OSError as error:
        print(f"amp: cannot read the token file {args.token_file}: {error}", file=err)
        return _EXIT_UNREACHABLE
    _show_upstream_at(args.url, err)
    run_id = args.run_id or f"scenario-{uuid.uuid4().hex[:12]}"
    own_client = client is None
    http = client if client is not None else httpx2.Client(base_url=args.pii_url, timeout=60.0)
    try:
        result = SCENARIOS[args.scenario](http, token=token, run_id=run_id)
    except ScenarioError as error:
        print(f"amp: scenario {args.scenario}: {error}", file=err)
        return _EXIT_SCENARIO_FAILED
    finally:
        if own_client:
            http.close()
    line = json.dumps(result, ensure_ascii=False)
    print(line, file=out)
    if args.result_file:
        Path(args.result_file).write_text(line + "\n", encoding="utf-8")
    return 0 if result["passed"] else _EXIT_SCENARIO_FAILED


def _sandbox_scenario(
    args: argparse.Namespace, client: httpx2.Client | None, out: TextIO, err: TextIO
) -> int:
    own_client = client is None
    http = client if client is not None else httpx2.Client(base_url=args.url, timeout=60.0)
    try:
        _show_upstream(http, err)
        result = run_sandbox_scenario(
            http,
            args.scenario,
            workspace=args.workspace or SCENARIO_WORKSPACE,
            base=args.base or SCENARIO_BASE_COMMIT,
            timeout=args.timeout,
            agent=args.agent or SCRIPTED_AGENT,
            outputs_dir=args.outputs_dir,
        )
    except ScenarioError as error:
        print(f"amp: scenario {args.scenario}: {error}", file=err)
        return _EXIT_SCENARIO_FAILED
    except httpx2.TransportError as error:
        print(f"amp: cannot reach the sandbox service at {args.url}: {error}", file=err)
        return _EXIT_UNREACHABLE
    finally:
        if own_client:
            http.close()
    line = json.dumps(result, ensure_ascii=False)
    print(line, file=out)
    if args.result_file:
        Path(args.result_file).write_text(line + "\n", encoding="utf-8")
    return 0 if result["passed"] else _EXIT_SCENARIO_FAILED


def _alert_test(
    args: argparse.Namespace, client: httpx2.Client | None, out: TextIO, err: TextIO
) -> int:
    own_client = client is None
    http = (
        client
        if client is not None
        else httpx2.Client(base_url=args.alertmanager_url, timeout=30.0)
    )
    try:
        result = alert_test(http, test_id=args.test_id or new_test_id(), timeout=args.timeout)
    except AlertmanagerError as error:
        print(f"amp: {error}", file=err)
        return _EXIT_ALERT_FAILED
    except httpx2.TransportError as error:
        print(f"amp: cannot reach Alertmanager at {args.alertmanager_url}: {error}", file=err)
        return _EXIT_UNREACHABLE
    finally:
        if own_client:
            http.close()
    line = json.dumps(result)
    print(line, file=out)
    if args.result_file:
        Path(args.result_file).write_text(line + "\n", encoding="utf-8")
    return 0 if result["passed"] else _EXIT_ALERT_FAILED


def _eval(argv: list[str], out: TextIO, err: TextIO) -> int:
    try:  # imported here: it loads Presidio and spaCy, which the run commands do not need
        from amp_eval.cli import main as eval_main
    except ImportError:
        print("amp: amp eval needs the amp-eval package (install amp-cli[eval])", file=err)
        return _EXIT_REFUSED
    return eval_main(argv, out=out, err=err)


def _accepted(response: httpx2.Response) -> httpx2.Response:
    if response.status_code >= 400:
        try:
            message = cast(dict[str, object], response.json()).get("error", response.text)
        except (ValueError, AttributeError):
            message = response.text
        raise _RefusedError(f"the sandbox service refused ({response.status_code}): {message}")
    return response


def _json(response: httpx2.Response) -> object:
    return _accepted(response).json()


def _show_upstream_at(url: str, err: TextIO) -> None:
    """:func:`_show_upstream` for a scenario that does not need the sandbox service, and in
    ``./setup``'s smoke test cannot reach it: then the upstream is "unknown"."""
    with httpx2.Client(base_url=url, timeout=_UPSTREAM_TIMEOUT_S) as http:
        try:
            _show_upstream(http, err)
        except httpx2.TransportError:
            print("amp: model upstream: unknown", file=err)


def _show_upstream(http: httpx2.Client, err: TextIO) -> None:
    """Name the active model upstream; "unknown" when the service cannot tell."""
    response = http.get(f"{RUN_INTERFACE}/upstream")
    answer: dict[str, object] = {}
    if response.status_code == 200:
        try:
            parsed: object = response.json()
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            answer = cast(dict[str, object], parsed)
    name, leaving = answer.get("name"), answer.get("leaving")
    if name != "anthropic" and leaving == "anthropic":
        # Until the pod with the token is gone, nobody can promise "no cost".
        print(
            f"amp: model upstream: the switch to {name} is not complete: real Claude may still "
            "answer, and this run may cost money. Check with deploy/upstream.sh status, "
            "finish with deploy/upstream.sh mock.",
            file=err,
        )
        return
    shown = _UPSTREAMS.get(name, name) if isinstance(name, str) else "unknown"
    print(f"amp: model upstream: {shown}", file=err)


def _run(http: httpx2.Client, args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    body: dict[str, object] = {"agent": args.agent, "task": args.task}
    if args.run_scenario is not None:
        # The sandbox service checks it against the catalog.
        body["scenario"] = args.run_scenario
    if args.time_limit is not None:
        # It says how much is allowed, too.
        body["time_limit_seconds"] = args.time_limit * 60
    _show_upstream(http, err)
    if args.repository is None:
        body |= {"workspace_repository": args.workspace, "base_commit": args.base}
    else:
        start = find_start_commit(args.repository, args.base or "HEAD")
        print(f"amp: start commit {start.commit}, handed over without its history", file=err)
        if start.uncommitted:
            changes = "change is" if start.uncommitted == 1 else "changes are"
            print(f"amp: {start.uncommitted} uncommitted {changes} left out", file=err)
        check_repository_config(start, err)
        body |= {"repository_id": hand_over(http, start, _json), "base_commit": start.commit}
    accepted = cast(dict[str, object], _json(http.post(f"{RUN_INTERFACE}/runs", json=body)))
    if args.no_wait:
        print(json.dumps(accepted), file=out)
        return 0
    run_id = str(accepted["run_id"])
    run = _ended(http, run_id, cast(float, args.timeout))
    show_checks(http, run, _accepted, err)
    show_usage(run, err)
    print(json.dumps(run), file=out)
    return _exit_code(run)


def _ended(http: httpx2.Client, run_id: str, timeout: float) -> dict[str, object]:
    """The run once it has ended."""
    deadline = time.monotonic() + timeout
    while True:
        run = cast(dict[str, object], _json(http.get(f"{RUN_INTERFACE}/runs/{run_id}")))
        if run["status"] != "running":
            return run
        if time.monotonic() > deadline:
            raise _RefusedError(
                f"run {run_id} still running after {timeout:g}s: amp follow {run_id} follows it"
                f" to its end, amp stop {run_id} ends it"
            )
        time.sleep(_POLL_INTERVAL_S)


def _exit_code(run: dict[str, object]) -> int:
    """What ``amp`` exits with for a run that has ended."""
    if run["status"] == "killed":
        return _EXIT_KILLED
    exit_code = run["exit_code"]
    if exit_code == 0 and not passed(run):
        return _EXIT_CHECKS_NOT_PASSED
    return exit_code if isinstance(exit_code, int) else _EXIT_KILLED


def _run_id(args: argparse.Namespace) -> str:
    """The run a command names; its id becomes part of a path."""
    run_id = cast(str, args.run_id)
    if RUN_ID.fullmatch(run_id) is None:
        raise _RefusedError(f"{run_id!r} is not a run id: see amp runs")
    return run_id


def _stop(http: httpx2.Client, args: argparse.Namespace, out: TextIO) -> int:
    run_id = _run_id(args)
    _json(http.post(f"{RUN_INTERFACE}/runs/{run_id}/stop"))
    run = _ended(http, run_id, _STOP_WAIT_S)
    # The error says how it ended, and what went wrong besides.
    print(f"{run_id}: {harmless(str(run['error']))}", file=out)
    return 0


def _follow(http: httpx2.Client, args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    run_id = _run_id(args)
    view = RunView(out)
    try:
        for entry in entries_until_the_end(http, run_id, _accepted):
            if not args.json:
                view.take(entry)
            elif entry is not None:
                # ASCII: what an entry says cannot act on the terminal here either.
                print(json.dumps(entry), file=out, flush=True)
        view.end()
    except KeyboardInterrupt:
        print(f"amp: stopped following; the run {run_id} goes on", file=err)
        return _EXIT_INTERRUPTED
    run = cast(dict[str, object], _json(http.get(f"{RUN_INTERFACE}/runs/{run_id}")))
    print(f"amp: run {run_id}: {run['status']}", file=err)
    show_checks(http, run, _accepted, err)
    show_usage(run, err)
    return _exit_code(run)


def _runs(http: httpx2.Client, args: argparse.Namespace, out: TextIO) -> int:
    runs = cast(list[dict[str, object]], _json(http.get(f"{RUN_INTERFACE}/runs")))
    if args.status is not None:
        runs = [run for run in runs if run["status"] == args.status]
    if args.json:
        # All in ASCII: what a task or an error holds cannot act on the terminal.
        print(json.dumps(runs), file=out)
        return 0
    for run in runs:
        scenario = run.get("scenario") or "-"
        status = run["status"] if passed(run) else f"{run['status']}, checks not passed"
        if run.get("outputs_removed_at") is not None:
            status = f"{status}, outputs removed {run['outputs_removed_at']}"
        print(
            f"{run['run_id']}  {status}  {scenario}  {run['agent']}  {run['task']!r}",
            file=out,
        )
    return 0


def _kill(http: httpx2.Client, args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    # The key proxy first: it stops every model call at once, whatever runs are doing.
    state = "released" if args.release else "active"
    switched = _set_kill_switch(shlex.split(args.kubectl), state, err)
    if switched:
        print(f"kill switch: {state}", file=out)
    if args.release:
        _json(http.post(f"{RUN_INTERFACE}/kill/release"))
        print("runs may start again", file=out)
    else:
        result = cast(dict[str, object], _json(http.post(f"{RUN_INTERFACE}/kill")))
        killed = cast(list[str], result["killed_runs"])
        print(
            f"killed {len(killed)} run(s), destroyed {result['destroyed_sandboxes']} sandbox(es)",
            file=out,
        )
    return 0 if switched else _EXIT_KILL_SWITCH_FAILED


def _set_kill_switch(kubectl: list[str], state: str, err: TextIO) -> bool:
    """Write ``state`` into the key proxy's kill-switch ConfigMap; False if it failed."""
    patch = json.dumps({"data": {"state": state}})
    namespace = ["--namespace", KILL_SWITCH_NAMESPACE]
    command = [*kubectl, *namespace, "patch", "configmap", KILL_SWITCH_CONFIGMAP]
    failure = _kubectl([*command, "--type", "merge", "--patch", patch])
    if failure is not None:
        print(f"amp: cannot set the key proxy's kill switch to {state}: {failure}", file=err)
        return False
    # The kubelet updates a ConfigMap volume on its sync period (a minute or more), and at
    # once when the pod changes: a new annotation makes the key proxy see the switch now.
    refresh = _kubectl(
        [
            *kubectl,
            *namespace,
            "annotate",
            "pods",
            "--selector",
            KEY_PROXY_SELECTOR,
            "--overwrite",
            f"{_KILL_SWITCH_ANNOTATION}={state}-{time.time_ns()}",
        ]
    )
    if refresh is not None:
        print(
            f"amp: the kill switch is {state}, but the key proxy may take up to a few "
            f"minutes to see it: {refresh}",
            file=err,
        )
    return True


def _kubectl(command: list[str]) -> str | None:
    """Run a kubectl command; None on success, else why it failed."""
    try:
        done = subprocess.run(  # noqa: S603 - a fixed command; the kubectl comes from the user
            command,
            capture_output=True,
            text=True,
            timeout=_KUBECTL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if done.returncode != 0:
        return done.stderr.strip() or f"{command[0]} exited {done.returncode}"
    return None
