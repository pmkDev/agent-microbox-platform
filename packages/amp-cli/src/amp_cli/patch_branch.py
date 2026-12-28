"""``amp branch``: a run's patch as one commit on a new local branch, on top of the run's
start commit.

The patch comes from an untrusted agent, and the repository is the developer's own. So git
applies the patch in an empty repository of its own, which only borrows the developer's
objects: it has no files, no hooks and no configuration, so nothing that the patch or the
repository names (a filter, a diff or merge driver, a hook) can run there. The developer's
repository then gets the new objects, checked by git, and one new branch. Its files, index,
current branch and configuration are not touched.
"""

import argparse
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO, cast

import httpx2
from amp_common.ids import RUN_ID

from amp_cli.follow import Accepted
from amp_cli.local_git import LocalRepositoryError, local_git
from amp_cli.run_interface import RUN_INTERFACE

_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: ``git var``'s answer: name, address, and the time as seconds and zone.
_IDENTITY = re.compile(r"(?P<name>.*) <(?P<email>.*)> (?P<date>\d+ [+-]\d{4})", re.DOTALL)


class PatchBranchError(Exception):
    """The run's patch does not go on a branch; the message says why."""


@dataclass(frozen=True)
class _Checks:
    """What the platform's checks said about the patch."""

    #: For people, one line.
    summary: str
    #: Whether the patch needs the developer's confirmation.
    failed: bool


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """What ``amp branch`` takes."""
    parser.add_argument("run_id", metavar="RUN_ID", help="the run whose patch it is")
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(),
        metavar="PATH",
        help="the repository on this machine that the run started from (default: this directory)",
    )
    parser.add_argument(
        "--branch", metavar="NAME", help="the new branch's name (default: amp/RUN_ID)"
    )
    parser.add_argument(
        "--accept-failed-checks",
        action="store_true",
        help="put the patch on a branch although its checks failed",
    )


def patch_branch(
    http: httpx2.Client, args: argparse.Namespace, accepted: Accepted, out: TextIO, err: TextIO
) -> int:
    """Run ``amp branch``. Raises PatchBranchError and LocalRepositoryError."""
    run_id = cast(str, args.run_id)
    if RUN_ID.fullmatch(run_id) is None:
        raise PatchBranchError(f"{run_id!r} is not a run id")
    run = cast(dict[str, Any], accepted(http.get(f"{RUN_INTERFACE}/runs/{run_id}")).json())
    if run["status"] == "running":
        raise PatchBranchError(f"run {run_id} has not ended yet")
    if run["outputs"].get("patch") is None:
        if run.get("outputs_removed_at") is not None:
            # The service says whether there was one, and when it was removed.
            answer = http.get(f"{RUN_INTERFACE}/runs/{run_id}/outputs/patch")
            if answer.status_code != 404 or answer.json().get("code") != "unknown_output":
                accepted(answer)
        raise PatchBranchError(f"run {run_id} has no patch (status: {run['status']})")
    start = str(run["base_commit"])
    if _COMMIT.fullmatch(start) is None:
        raise PatchBranchError(f"run {run_id} names no commit as its start commit: {start!r}")
    checks = _checks(run)
    if checks.failed and not args.accept_failed_checks:
        raise PatchBranchError(
            f"{checks.summary}. To put the patch of run {run_id} on a branch all the same, "
            "add --accept-failed-checks"
        )

    repository = cast(Path, args.repository)
    branch = cast(str, args.branch or f"amp/{run_id}")
    _check_start_commit(repository, start)
    _check_new_branch(repository, branch)
    patch = accepted(http.get(f"{RUN_INTERFACE}/runs/{run_id}/outputs/patch")).content
    message = (
        f"Patch of AMP run {run_id}\n\n"
        f"Agent: {run['agent']}\nStatus: {run['status']}\n{checks.summary}\n"
    )
    commit = _commit_patch(repository, start, patch, message)
    _create_branch(repository, branch, commit)

    if run["status"] != "succeeded":
        print(f"amp: the run did not succeed (status: {run['status']})", file=err)
    print(f"amp: {checks.summary}", file=err)
    print(
        f"amp: the patch is commit {commit} on the start commit {start}. An agent wrote it: "
        "read it before you check it out or run it",
        file=err,
    )
    print(branch, file=out)
    return 0


def _checks(run: dict[str, Any]) -> _Checks:
    """The run's check results. ``checks`` is a list with each check's ``name`` and
    ``result``, empty when none ran, and missing in the answer of a service from before it ran
    checks. Whatever is not clearly passed has failed."""
    checks: object = run.get("checks")
    if checks is None or checks == []:
        return _Checks("Checks: none ran on this patch", failed=False)
    if not isinstance(checks, list):
        return _Checks("Checks: the result cannot be read", failed=True)
    failed: list[str] = []
    for check in cast(list[object], checks):
        fields = cast(dict[str, object], check) if isinstance(check, dict) else {}
        if fields.get("result") != "passed":
            failed.append(json.dumps(fields.get("name")))
    if failed:
        return _Checks(f"Checks: not passed: {', '.join(failed)}", failed=True)
    return _Checks("Checks: passed", failed=False)


def _check_start_commit(repository: Path, start: str) -> None:
    if not repository.is_dir():
        raise LocalRepositoryError(f"{repository} is not a directory")
    local_git(repository, "rev-parse", "--git-dir")
    try:
        local_git(repository, "cat-file", "-e", f"{start}^{{commit}}")
    except LocalRepositoryError as error:
        raise LocalRepositoryError(
            f"{repository} does not have the run's start commit {start}: name the repository "
            "the run started from with --repository, or fetch the commit first"
        ) from error


def _check_new_branch(repository: Path, branch: str) -> None:
    ref = f"refs/heads/{branch}"
    try:
        if branch.startswith("-") or branch == "HEAD":
            raise LocalRepositoryError("reserved by git")
        local_git(repository, "check-ref-format", ref)
    except LocalRepositoryError as error:
        raise LocalRepositoryError(f"{branch!r} is not a valid branch name") from error
    taken = LocalRepositoryError(
        f"{repository} already has a branch {branch!r}: name another one with --branch"
    )
    if local_git(repository, "for-each-ref", "--format=%(refname)", ref) == ref:
        raise taken
    # A symbolic ref that points to no branch is not listed.
    try:
        local_git(repository, "symbolic-ref", "--quiet", ref)
    except LocalRepositoryError:
        pass
    else:
        raise taken
    # A branch without a commit has no ref, but its worktree would be on the new commit.
    if f"branch {ref}" in local_git(repository, "worktree", "list", "--porcelain").splitlines():
        raise taken


def _commit_patch(repository: Path, start: str, patch: bytes, message: str) -> str:
    """Commit ``patch`` on top of ``start``; the commit, which no branch has yet."""
    identities: dict[str, str] = {}
    for role in ("AUTHOR", "COMMITTER"):
        identity = _IDENTITY.fullmatch(local_git(repository, "var", f"GIT_{role}_IDENT"))
        if identity is None:
            raise LocalRepositoryError(f"git does not say who commits in {repository}")
        for part, value in identity.groupdict().items():
            identities[f"GIT_{role}_{part.upper()}"] = value
    objects = local_git(repository, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="amp-branch-") as directory:
        scratch = _Scratch(Path(directory), start, Path(objects), identities)
        scratch.git("read-tree", start)
        try:
            # Into the index alone, byte for byte: no file is written.
            scratch.git("apply", "--cached", "--whitespace=nowarn", stdin=patch)
        except LocalRepositoryError as error:
            raise PatchBranchError(
                f"the patch does not apply to the start commit {start}: {error}"
            ) from error
        tree = scratch.git("write-tree").decode().strip()
        _refuse_what_a_box_may_not_change(scratch, start, tree)
        commit = scratch.git("commit-tree", tree, "-p", start, stdin=message.encode())
        new = commit.decode().strip()
        pack = scratch.git(
            "pack-objects", "--revs", "--stdout", "--quiet", stdin=f"{new}\n^{start}\n".encode()
        )
    # --strict: git checks what it takes over, such as names that mean .git somewhere.
    local_git(repository, "unpack-objects", "--strict", "-q", stdin=pack)
    return new


def _refuse_what_a_box_may_not_change(scratch: "_Scratch", start: str, tree: str) -> None:
    """agent-microbox's INV-32 once more, because this writes into the user's repository: no
    workflow, which would run as soon as the branch is pushed, and no symlink. A submodule
    entry is refused there too: it brings in code that the patch does not show. git itself has
    refused every path into a ``.git``. The size limit is the backend's setting."""
    # A .gitmodules can ask git to leave its submodules out of this list. git reads none in a
    # bare repository; --ignore-submodules=none does not leave it to that.
    options = ("-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none")
    # For each change ":<old mode> <new mode> <old id> <new id> <kind>" and the path.
    fields = scratch.git("diff-tree", *options, start, tree).split(b"\0")
    refused: list[str] = []
    for change, raw_path in zip(fields[::2], fields[1::2], strict=False):
        path = raw_path.decode(errors="replace")
        mode = change.split()[1]
        if [part.lower() for part in path.split("/")[:2]] == [".github", "workflows"]:
            refused.append(f"{path} (workflow)")
        if mode == b"120000":
            refused.append(f"{path} (symlink)")
        elif mode == b"160000":
            refused.append(f"{path} (submodule)")
    if refused:
        more = f" and {len(refused) - 5} more" if len(refused) > 5 else ""
        raise PatchBranchError(
            "the patch changes what no run may change: " + ", ".join(refused[:5]) + more
        )


class _Scratch:
    """An empty bare repository that borrows ``objects`` and knows nothing of the user's git
    but who commits."""

    def __init__(
        self, directory: Path, start: str, objects: Path, identities: dict[str, str]
    ) -> None:
        self._directory = directory
        self._git_dir = directory / "patch.git"
        self._environment = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(directory),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_NO_LAZY_FETCH": "1",
            **identities,
        }
        object_format = "sha256" if len(start) == 64 else "sha1"
        self.git("init", "--quiet", "--bare", "--template=", f"--object-format={object_format}")
        # The start commit's parents are not needed, and may not be there.
        (self._git_dir / "shallow").write_text(f"{start}\n")
        (self._git_dir / "objects" / "info").mkdir(exist_ok=True)
        alternates = self._git_dir / "objects" / "info" / "alternates"
        alternates.write_bytes(os.fsencode(objects) + b"\n")

    def git(self, *args: str, stdin: bytes = b"") -> bytes:
        done = subprocess.run(  # noqa: S603 - fixed git arguments
            ["git", "-c", "core.protectHFS=true", f"--git-dir={self._git_dir}", *args],  # noqa: S607
            cwd=self._directory,
            env=self._environment,
            input=stdin,
            capture_output=True,
            check=False,
        )
        if done.returncode != 0:
            message = done.stderr.decode(errors="replace").strip()
            raise LocalRepositoryError(f"git {args[0]} failed on the patch: {message}")
        return done.stdout


def _create_branch(repository: Path, branch: str, commit: str) -> None:
    """Create ``branch`` at ``commit``, unless it exists by now."""
    # A new ref would run the user's hooks: those in a directory (local_git) and, in newer
    # versions of git, those in the configuration, which have to be switched off by name.
    names = local_git(repository, "config", "--list", "--null", "--name-only").split("\0")
    hooks = {name.rpartition(".")[0] for name in names if name.count(".") > 1}
    off = {f"{hook}.enabled=false" for hook in hooks if hook.startswith("hook.")}
    if any("=" in setting.removesuffix("=false") for setting in off):
        raise LocalRepositoryError(
            f"{repository} has a git hook in its configuration that cannot be switched off"
        )
    nothing = "0" * len(commit)
    update = ("update-ref", "--no-deref", "-m", "amp branch", f"refs/heads/{branch}")
    local_git(repository, *update, commit, nothing, options=tuple(sorted(off)))
