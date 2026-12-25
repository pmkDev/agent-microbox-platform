"""A repository on this machine, on its way to the sandbox service: one commit of it, packed
without its history (:mod:`amp_sandbox.workspace`) and handed over through the run interface
(docs/run-interface.md)."""

import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx2
from amp_sandbox.backend import BackendError
from amp_sandbox.workspace import bundle_start_commit

from amp_cli.local_git import LocalRepositoryError as LocalRepositoryError
from amp_cli.local_git import local_git
from amp_cli.run_interface import RUN_INTERFACE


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
    objects = local_git(repository, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    try:
        commit = local_git(
            repository, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"
        )
    except LocalRepositoryError as error:
        raise LocalRepositoryError(f"{repository} has no commit {revision!r}") from error
    uncommitted = 0
    if local_git(repository, "rev-parse", "--is-inside-work-tree") == "true":
        # Each file, whatever the user's configuration shows them.
        status = ("status", "--porcelain", "--no-renames", "--untracked-files=all")
        uncommitted = len(local_git(repository, *status).splitlines())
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
