"""What ``amp run --repository`` says about the repository config before it hands over."""

from typing import TextIO

from amp_sandbox.backend import BackendError
from amp_sandbox.repository_config import (
    CONFIG_NAME,
    EXAMPLE,
    read_microbox_policy,
    read_repository_config,
)

from amp_cli.handover import StartCommit
from amp_cli.local_git import LocalRepositoryError


def check_repository_config(start: StartCommit, err: TextIO) -> None:
    """Show how to write the config when ``start`` has none: the run goes on, with what the
    agent's image has and without checks. Raises RepositoryConfigError for one the platform
    would refuse, before anything is packed; which toolchains and how high limits it offers,
    only it knows. The same goes for a `.microbox.toml` with a refused key or one that cannot be
    read (:func:`read_microbox_policy`, the one rule): the command cannot tell the platform's
    mode, so it refuses in lite mode too, where the file would be ignored."""
    try:
        read_microbox_policy(start.objects.parent, start.commit)
        config = read_repository_config(start.objects.parent, start.commit)
    except BackendError as error:
        raise LocalRepositoryError(f"cannot read commit {start.commit}: {error}") from error
    if config is not None:
        return
    print(
        f"amp: the start commit has no {CONFIG_NAME}, so the agent gets no toolchain beyond its"
        f" image's, and no check runs on its patch. To change that, commit a"
        f" {CONFIG_NAME} at the root of the repository, such as:\n\n{EXAMPLE}",
        file=err,
    )
