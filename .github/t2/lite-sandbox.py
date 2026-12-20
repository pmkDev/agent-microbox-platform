"""T2 helper: one sandbox run on lite mode's Worker, driven directly at its API.

    AMP_T2_WORKER_TOKEN=<the Worker's API token> \
      uv run --locked --package amp-sandbox python .github/t2/lite-sandbox.py \
      <worker URL> <run id> <task>

Runs ``<task>`` as the agent in a fresh sandbox with an empty workspace, the way the
sandbox service's ContainerBackend does, and prints one JSON object: the run's summary,
its event records, the files the task left in the workspace and its PII counts. The checks in
check-lite-model-path.sh and check-kill-switch.sh read it. The token comes from the
environment, never the command line.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from amp_sandbox.backend import AgentDefinition, RunRequest
from amp_sandbox.container import ContainerBackend
from amp_sandbox.run import execute_run

AGENT = AgentDefinition("scripted", "scripted", ("offline",), "key-proxy")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed git arguments in a scratch repository
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def added_files(patch: bytes) -> dict[str, str]:
    """The files the patch adds, with their lines joined."""
    files: dict[str, list[str]] = {}
    current: str | None = None
    for line in patch.decode(errors="replace").splitlines():
        if line.startswith("+++ "):
            current = line.removeprefix("+++ b/") if line.startswith("+++ b/") else None
            if current is not None:
                files[current] = []
        elif current is not None and line.startswith("+"):
            files[current].append(line[1:])
    return {path: "\n".join(lines) for path, lines in files.items()}


def main() -> None:
    worker_url, run_id, task = sys.argv[1:4]
    backend = ContainerBackend(
        worker_url=worker_url,
        api_token=os.environ["AMP_T2_WORKER_TOKEN"],
        wall_clock_limit_s=300.0,
    )
    with tempfile.TemporaryDirectory() as scratch:
        repo = Path(scratch)
        git(repo, "init", "--quiet", "--initial-branch=main")
        (repo / "README.md").write_text("lite model path\n")
        git(repo, "add", "README.md")
        identity = ("-c", "user.name=t2", "-c", "user.email=t2@example.invalid")
        git(repo, *identity, "commit", "--quiet", "-m", "base")
        request = RunRequest(
            run_id=run_id,
            agent=AGENT,
            workspace_repository=repo.as_uri(),
            base_commit=git(repo, "rev-parse", "HEAD").strip(),
            task=task,
        )
        outputs = execute_run(backend, request)
    print(
        json.dumps(
            {
                "summary": outputs.summary.to_json(),
                "events": [json.loads(line) for line in outputs.events.decode().splitlines()],
                "files": added_files(outputs.patch),
                "pii": None if outputs.pii is None else vars(outputs.pii),
            }
        )
    )


if __name__ == "__main__":
    main()
