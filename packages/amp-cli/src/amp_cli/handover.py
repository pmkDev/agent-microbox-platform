"""A repository on this machine, on its way to the sandbox service: one commit of it, packed
without its history (:mod:`amp_sandbox.workspace`) and handed over through the run interface
(docs/run-interface.md)."""

import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx2
from amp_sandbox.backend import BackendError
from amp_sandbox.workspace import bundle_start_commit

from amp_cli.run_interface import RUN_INTERFACE

#: Variables that would point git at another repository than the one that was named.
_OTHER_REPOSITORY = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)


class LocalRepositoryError(Exception):
    """The repository on this machine cannot be handed over; the message says why."""


@dataclass(frozen=True)
class StartCommit:
    """The commit of a local repository that a run starts from."""

    commit: str
    #: Where the repository keeps its objects.
    objects: Path
    #: How many files have changes that no commit has, untracked ones included.
    uncommitted: int


def find_start_commit(repository: Path, revision: str) -> StartCommit:
    """``revision`` of the local ``repository``, read without changing anything there."""
    if not repository.is_dir():
        raise LocalRepositoryError(f"{repository} is not a directory")
    objects = _git(repository, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    try:
        commit = _git(
            repository, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"
        )
    except LocalRepositoryError as error:
        raise LocalRepositoryError(f"{repository} has no commit {revision!r}") from error
    uncommitted = 0
    if _git(repository, "rev-parse", "--is-inside-work-tree") == "true":
        # Each file, whatever the user's configuration shows them.
        status = ("status", "--porcelain", "--no-renames", "--untracked-files=all")
        uncommitted = len(_git(repository, *status).splitlines())
    return StartCommit(commit=commit, objects=Path(objects), uncommitted=uncommitted)


def hand_over(
    http: httpx2.Client, start: StartCommit, answer: Callable[[httpx2.Response], object]
) -> str:
    """Hand ``start`` over to the sandbox service; its repository id. ``answer`` reads a
    response, and raises for a refusal."""
    with tempfile.TemporaryDirectory(prefix="amp-handover-") as scratch:
        bundle = Path(scratch) / "start.bundle"
        try:
            bundle_start_commit(start.objects, start.commit, bundle)
        except BackendError as error:
            raise LocalRepositoryError(f"cannot pack commit {start.commit}: {error}") from error
        announcement = {"size_bytes": bundle.stat().st_size}
        announced = answer(http.post(f"{RUN_INTERFACE}/repositories", json=announcement))
        repository_id = str(cast(dict[str, object], announced)["repository_id"])
        with bundle.open("rb") as content:
            answer(http.put(f"{RUN_INTERFACE}/repositories/{repository_id}", content=content))
    return repository_id


def _git(repository: Path, *args: str) -> str:
    environment = {k: v for k, v in os.environ.items() if k not in _OTHER_REPOSITORY}
    done = subprocess.run(  # noqa: S603 - git, on the repository the user named
        # No background process, no lock that a git command of the user would run into, and
        # no fetch of what a partial clone lacks.
        ["git", "-c", "core.fsmonitor=false", *args],  # noqa: S607
        cwd=repository,
        env={**environment, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"},
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        message = done.stderr.decode(errors="replace").strip()
        raise LocalRepositoryError(f"git cannot read {repository}: {message}")
    return os.fsdecode(done.stdout).strip()
