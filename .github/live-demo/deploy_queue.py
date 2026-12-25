#!/usr/bin/env python3
"""Which deploy of the live demo goes on (.github/workflows/live-demo.yml; ticket #90).

A deploy waits for an approval, and may hold up every newer one while it does. So the
newest deploy replaces the older ones that have not started:

- ``deploy_queue.py supersede``, before a deploy asks for its approval: cancels every older
  deploy whose job has not started on a runner. One that has started is left alone; the
  concurrency group makes the newer one wait for it.
- ``deploy_queue.py check``, the first thing a started deploy does: fails when a newer
  deploy exists. This closes the race with an approval. A deploy is cancelled only when a
  newer one saw it before it started; then the newer one existed before this check, and
  this deploy stops here anyway, before it changes anything.

Both fail when a newer deploy is unfinished, so an older one, run again by hand, does not
replace it. A re-run of only the failed jobs skips ``supersede``; it queues behind the newer
one (``queue: max``) and still runs ``check``. Of kill switch runs only the name is read.

Needs ``gh`` with a token for the repository's Actions: read for ``check``, write for
``supersede``.
"""

import json
import os
import subprocess
import sys
import time
from typing import Any

#: A cancelled run ends within seconds; two minutes, then the newer deploy fails.
ATTEMPTS = 24


def _gh(*arguments: str, check: bool = True) -> str:
    return subprocess.run(  # noqa: S603
        ["gh", "api", *arguments],  # noqa: S607
        stdout=subprocess.PIPE,
        check=check,
        text=True,
    ).stdout


def _is_deploy(run: dict[str, Any]) -> bool:
    # A run started by hand is named after its action (the workflow's `run-name`). A name
    # this does not know is no deploy, so a kill switch run is never cancelled by mistake.
    return run["event"] == "push" or (
        run["event"] == "workflow_dispatch" and run["display_title"] == "deploy"
    )


def _unfinished_deploys(actions: str) -> list[dict[str, Any]]:
    # Every page, one workflow run a line: one that waits can be older than the newest 100.
    url = f"{actions}/workflows/live-demo.yml/runs?branch=main&per_page=100"
    listed = _gh("--paginate", url, "--jq", ".workflow_runs[]")
    # Not splitlines(): it also splits at characters a commit message may hold, like U+0085.
    runs = [json.loads(line) for line in listed.split("\n") if line]
    return [run for run in runs if run["status"] != "completed" and _is_deploy(run)]


def _started(actions: str, run: dict[str, Any]) -> bool:
    # The job's key in the workflow, which GitHub shows as its name while it has no `name`.
    jobs = json.loads(_gh(f"{actions}/runs/{run['id']}/jobs"))["jobs"]
    return any(
        job["name"] == "deploy" and job["status"] in ("in_progress", "completed") for job in jobs
    )


def _stop_for_a_newer_one(actions: str, own: int) -> None:
    newer = [run["run_number"] for run in _unfinished_deploys(actions) if run["run_number"] > own]
    if newer:
        sys.exit(f"::error::the newer deploy #{max(newer)} replaces this one: approve that one")


def _supersede(actions: str, own: int) -> None:
    pause = float(os.environ.get("DEPLOY_QUEUE_PAUSE_SECONDS", "5"))
    for _ in range(ATTEMPTS):
        waiting = False
        for run in _unfinished_deploys(actions):
            if run["run_number"] >= own or _started(actions, run):
                continue
            waiting = True
            print(f"deploy #{run['run_number']} has not started: cancelling it")
            # GitHub refuses when the run has just ended: the next look decides.
            _gh("--method", "POST", f"{actions}/runs/{run['id']}/cancel", check=False)
        if not waiting:
            return
        time.sleep(pause)
    sys.exit("::error::an older deploy that has not started could not be cancelled")


def main() -> None:
    actions = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions"
    own = int(os.environ["GITHUB_RUN_NUMBER"])
    match sys.argv[1:]:
        case ["check"]:
            _stop_for_a_newer_one(actions, own)
        case ["supersede"]:
            _stop_for_a_newer_one(actions, own)
            _supersede(actions, own)
        case _:
            sys.exit("usage: deploy_queue.py supersede | check")


if __name__ == "__main__":
    main()
