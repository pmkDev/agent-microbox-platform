"""git on a repository of this machine, on the user's behalf: it runs no hook, starts no
background process and fetches nothing."""

import os
import subprocess
from pathlib import Path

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
    """The repository on this machine cannot be used as asked; the message says why."""


def local_git(
    repository: Path, *args: str, options: tuple[str, ...] = (), stdin: bytes = b""
) -> str:
    """What ``git <args>`` answers in ``repository``. ``options`` are settings
    (``name=value``) for this one command."""
    environment = {k: v for k, v in os.environ.items() if k not in _OTHER_REPOSITORY}
    settings = ("core.fsmonitor=false", "core.hooksPath=/dev/null", *options)
    configured = [part for setting in settings for part in ("-c", setting)]
    done = subprocess.run(  # noqa: S603 - git, on the repository the user named
        ["git", *configured, *args],  # noqa: S607
        cwd=repository,
        # No lock that a git command of the user would run into, and no fetch of what a
        # partial clone lacks.
        env={**environment, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"},
        input=stdin,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        message = done.stderr.decode(errors="replace").strip()
        raise LocalRepositoryError(f"git {args[0]} failed in {repository}: {message}")
    return os.fsdecode(done.stdout).strip()
