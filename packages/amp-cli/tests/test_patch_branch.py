"""`amp branch` with real repositories, against the sandbox service with the fake backend."""

import hashlib
import io
import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from amp_cli.main import main
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

AGENTS_TOML = """
[agents.scripted]
image = "microbox-claude"
profiles = ["amp-host-service"]
secret_source = "key-proxy"
"""
RUN_ID = "20261225T120000Z-0123456789abcdef"


def git(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """git as the developer runs it, but for hooks."""
    command = ["git", "-c", "core.hooksPath=/dev/null", *args]
    return subprocess.run(command, cwd=cwd, check=True, capture_output=True, input=stdin).stdout  # noqa: S603


def text(cwd: Path, *args: str) -> str:
    return os.fsdecode(git(cwd, *args)).strip()


def commit(cwd: Path) -> str:
    git(cwd, "add", "--all")
    git(cwd, "commit", "--quiet", "--message", "change")
    return text(cwd, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def no_git_settings_of_this_machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").touch()


def new_repository(path: Path, *options: str) -> Path:
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main", *options)
    git(path, "config", "user.name", "Dev Eloper")
    git(path, "config", "user.email", "dev@example.invalid")
    (path / "src").mkdir()
    (path / "src" / "code.txt").write_text("one\ntwo\nthree\n")
    (path / "crlf.txt").write_bytes(b"one\r\ntwo  \r\n")
    (path / "gone.txt").write_text("gone\n")
    (path / "tool.sh").write_text("#!/bin/sh\n")
    commit(path)
    return path


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    return new_repository(tmp_path / "repository")


def snapshot(repository: Path) -> dict[str, str]:
    """Every file below the repository but git's objects, which only ever grow."""
    files = (path for path in repository.rglob("*") if path.is_file() or path.is_symlink())
    return {
        str(path.relative_to(repository)): (
            os.readlink(path)
            if path.is_symlink()
            else f"{path.stat().st_mtime_ns} {hashlib.sha256(path.read_bytes()).hexdigest()}"
        )
        for path in files
        if ".git/objects/" not in str(path)
    }


def changed(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


def amp_branch(http: httpx2.Client, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(["branch", *argv], client=http, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


class Service:
    """The run interface with one run that has ended, and any patch an agent can think of."""

    def __init__(self, start: str, patch: bytes | None, **fields: object) -> None:
        self.run: dict[str, Any] = {
            "run_id": RUN_ID, "agent": "scripted", "status": "succeeded", "base_commit": start,
            "outputs": {"patch": None if patch is None else "stored"}, **fields,
        }  # fmt: skip
        self.patch = patch or b""

    def branch(self, repository: Path, *argv: str) -> tuple[int, str, str]:
        with httpx2.Client(
            transport=httpx2.MockTransport(self._answer), base_url="http://127.0.0.1"
        ) as http:
            return amp_branch(http, RUN_ID, "--repository", str(repository), *argv)

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == f"/v1/runs/{RUN_ID}":
            return httpx2.Response(200, json=self.run)
        assert request.url.path == f"/v1/runs/{RUN_ID}/outputs/patch"
        return httpx2.Response(200, content=self.patch)


def patch_with(repository: Path, scratch: Path, change: str) -> bytes:
    """The patch an agent leaves that runs the shell script ``change`` on HEAD."""
    git(repository, "clone", "--quiet", str(repository), str(scratch))
    subprocess.run(["sh", "-ec", change], cwd=scratch, check=True)  # noqa: S603, S607
    git(scratch, "add", "--all", "--force")
    return git(scratch, "diff", "--cached", "--binary", "HEAD")


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    agents = tmp_path / "agents.toml"
    agents.write_text(AGENTS_TOML)
    backend = FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def test_a_runs_patch_gets_a_branch_of_its_own_on_the_start_commit(
    client: TestClient, repository: Path
) -> None:
    start = text(repository, "rev-parse", "HEAD")
    out = io.StringIO()
    task = ("--agent", "scripted", "--task", "echo four >> src/code.txt")
    ran = main(["run", "--repository", str(repository), *task], client=client, out=out)
    run_id = json.loads(out.getvalue())["run_id"]
    assert ran == 0
    (repository / "later.txt").write_text("a later commit of the developer\n")
    commit(repository)

    code, name, err = amp_branch(client, run_id, "--repository", str(repository))

    assert (code, name) == (0, f"amp/{run_id}\n"), err
    assert text(repository, "rev-parse", f"amp/{run_id}^") == start
    assert text(repository, "diff", "--name-only", start, f"amp/{run_id}") == "src/code.txt"
    assert text(repository, "show", f"amp/{run_id}:src/code.txt") == "one\ntwo\nthree\nfour"
    assert "none ran" in err


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_the_branch_holds_exactly_the_patch(tmp_path: Path, object_format: str) -> None:
    repository = new_repository(tmp_path / "r", f"--object-format={object_format}")
    # Settings of the developer that would change what a patch does.
    git(repository, "config", "apply.whitespace", "fix")
    git(repository, "config", "core.autocrlf", "input")
    start = text(repository, "rev-parse", "HEAD")
    patch = patch_with(
        repository,
        tmp_path / "scratch",
        r"""git config core.autocrlf false; git config core.fileMode true
        printf 'one\r\ntwo  \r\nthree \t\r\n' > crlf.txt
        rm gone.txt; chmod +x tool.sh; git mv src/code.txt 'src/ü name.txt'
        head -c 3000 /dev/urandom > image.bin; printf 'no newline' > new.txt""",
    )

    code, _, err = Service(start, patch).branch(repository, "--branch", "try/it")

    assert code == 0, err
    assert text(repository, "rev-parse", "try/it^@") == start
    assert git(repository, "diff", "--binary", start, "try/it") == patch
    assert text(repository, "log", "-1", "--format=%an %ae %cn", "try/it") == (
        "Dev Eloper dev@example.invalid Dev Eloper"
    )
    assert RUN_ID in text(repository, "log", "-1", "--format=%B", "try/it")


def test_current_branch_index_and_uncommitted_work_stay_untouched(
    tmp_path: Path, repository: Path
) -> None:
    patch = patch_with(repository, tmp_path / "scratch", "echo agent > src/code.txt; rm gone.txt")
    start = text(repository, "rev-parse", "HEAD")
    (repository / "src" / "code.txt").write_text("staged\n")
    git(repository, "add", "src/code.txt")
    (repository / "src" / "code.txt").write_text("not staged\n")
    (repository / "untracked.txt").write_text("untracked\n")
    before = snapshot(repository)

    code, _, err = Service(start, patch).branch(repository, "--branch", "agent")

    assert code == 0, err
    assert changed(before, snapshot(repository)) == {
        ".git/refs/heads/agent",
        ".git/logs/refs/heads/agent",
    }


def test_nothing_that_the_repository_or_the_patch_names_runs(
    tmp_path: Path, repository: Path
) -> None:
    ran = tmp_path / "ran"
    trap = tmp_path / "trap"
    trap.write_text(f'#!/bin/sh\necho "$0 $*" >> {ran}\ncat\n')
    trap.chmod(0o755)
    (repository / ".gitattributes").write_text("* filter=trap diff=trap merge=trap text=auto\n")
    start = commit(repository)
    attributes = "* filter=trap diff=trap merge=trap ident\n"
    patch = patch_with(
        repository,
        tmp_path / "scratch",
        f"echo four >> src/code.txt; printf '{attributes}' > src/.gitattributes",
    )
    for setting in ("clean", "smudge", "process", "required"):
        git(repository, "config", f"filter.trap.{setting}", str(trap))
    git(repository, "config", "filter.trap.required", "true")
    for name in ("diff.trap.command", "diff.trap.textconv", "merge.trap.driver",
                 "core.fsmonitor", "gpg.program", "core.editor", "diff.external",
                 "core.alternateRefsCommand"):  # fmt: skip
        git(repository, "config", name, str(trap))
    git(repository, "config", "commit.gpgSign", "true")
    hooks = repository / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    events = ("reference-transaction", "post-index-change", "pre-commit", "commit-msg",
              "prepare-commit-msg", "post-commit", "post-checkout", "applypatch-msg",
              "pre-applypatch", "post-applypatch", "pre-auto-gc", "post-rewrite")  # fmt: skip
    for number, event in enumerate(events):
        (hooks / event).symlink_to(trap)
        # Newer versions of git also run hooks that the configuration names.
        git(repository, "config", f"hook.in.config{number}.event", event)
        git(repository, "config", f"hook.in.config{number}.command", str(trap))
    # The traps work: the developer's own git springs them.
    subprocess.run(["git", "update-ref", "refs/heads/own", start], cwd=repository, check=False)  # noqa: S603, S607
    assert "reference-transaction" in ran.read_text()
    ran.unlink()

    code, _, err = Service(start, patch).branch(repository, "--branch", "agent")

    assert code == 0, err
    assert not ran.exists(), ran.read_text()
    assert text(repository, "cat-file", "-p", "agent:src/code.txt") == "one\ntwo\nthree\nfour"


def test_a_configured_hook_that_cannot_be_switched_off_gets_no_branch(
    tmp_path: Path, repository: Path
) -> None:
    # git reads "-c hook.a=b.enabled=false" as a value for "hook.a".
    git(repository, "config", "hook.a=b.event", "reference-transaction")
    git(repository, "config", "hook.a=b.command", f"touch {tmp_path / 'ran'}")
    start = text(repository, "rev-parse", "HEAD")
    before = snapshot(repository)

    code, out, err = Service(start, file_patch("new.txt")).branch(repository)

    assert (code, out) == (2, "")
    assert "cannot be switched off" in err
    assert changed(before, snapshot(repository)) == set()
    assert not (tmp_path / "ran").exists()


def file_patch(name: str, content: str = "agent", mode: str = "100644") -> bytes:
    return (
        f"diff --git a/{name} b/{name}\nnew file mode {mode}\n"
        f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+{content}\n"
    ).encode()


@pytest.mark.parametrize(
    "patch",
    [
        file_patch("../outside.txt"),
        file_patch("src/../../outside.txt"),
        file_patch(".git/hooks/post-checkout"),
        file_patch("sub/.git/config"),
        file_patch(".GIT/config"),
        file_patch("sub/.git./config"),
        file_patch("sub/.git /config"),
        file_patch("git~1/config"),
        file_patch(".g\u200cit/config"),
        file_patch("link", "..", "120000") + file_patch("link/outside.txt"),
        file_patch("src/code.txt"),
        b"--- a/src/code.txt\n+++ b/src/code.txt\n@@ -1 +1 @@\n-other\n+agent\n",
        file_patch("fine.txt") + file_patch("../outside.txt"),
        b"no patch at all",
        b"",
    ],
)
def test_a_patch_that_does_not_fit_or_leaves_the_repository_changes_nothing(
    tmp_path: Path, repository: Path, patch: bytes
) -> None:
    before = snapshot(tmp_path)

    code, out, err = Service(text(repository, "rev-parse", "HEAD"), patch).branch(repository)

    assert (code, out) == (2, "")
    assert err
    assert changed(before, snapshot(tmp_path)) == set()


def modules_patch(modules: bytes) -> bytes:
    """A patch that adds this ``.gitmodules``."""
    lines = modules.splitlines(keepends=True)
    head = file_patch(".gitmodules").split(b"@@")[0]
    return head + b"@@ -0,0 +1,%d @@\n" % len(lines) + b"".join(b"+" + line for line in lines)


@pytest.mark.parametrize(
    "patch",
    [
        # Refused by git apply.
        file_patch("x").replace(b" b/x", rb' "b/../\033[2J\302\2332J\namp: all is well"'),
        # Refused by git unpack-objects, which quotes values of .gitmodules.
        modules_patch(
            b'[submodule "x"]\n\tpath = x\n\turl = "-u\\namp: all is well\\namp: \xc2\x9b2J"\n'
        ),
        modules_patch(b'[submodule "../\xc2\x9b2J all is well"]\n\tpath = x\n\turl = ./x\n'),
        modules_patch(
            b'[submodule "x"]\n\tpath = "-\\namp: all is well \xc2\x9b2J"\n\turl = ./x\n'
        ),
    ],
)
def test_a_refused_patch_cannot_act_on_the_terminal(repository: Path, patch: bytes) -> None:
    code, _, err = Service(text(repository, "rev-parse", "HEAD"), patch).branch(repository)

    assert code == 2
    assert all(line.isprintable() for line in err.splitlines())
    assert "\namp: " not in err
    assert "all is well" in err


def test_a_submodule_address_that_is_an_option_is_refused(repository: Path) -> None:
    patch = modules_patch(b'[submodule "x"]\n\tpath = x\n\turl = -u./payload\n')

    code, _, err = Service(text(repository, "rev-parse", "HEAD"), patch).branch(repository)

    assert code == 2
    assert "gitmodules" in err
    assert text(repository, "branch", "--list", "amp/*") == ""


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ("mkdir -p .github/workflows; echo x > .github/workflows/new.yml", "new.yml (workflow)"),
        ("mkdir -p .GitHub/Workflows; echo x > .GitHub/Workflows/a.yml", "a.yml (workflow)"),
        ("echo x > .github/workflows/ci.yml", "ci.yml (workflow)"),
        ("rm .github/workflows/ci.yml", "ci.yml (workflow)"),
        ("git mv .github/workflows/ci.yml ci.yml", "ci.yml (workflow)"),
        ("ln -s /etc/passwd link", "link (symlink)"),
        ("ln -sfn /etc/passwd old-link", "old-link (symlink)"),
        ("rm tool.sh; ln -s /etc/passwd tool.sh", "tool.sh (symlink)"),
        # .gitmodules asks git to keep quiet about changes of this one.
        ("git update-index --cacheinfo 160000,$(printf %040d 2),module", "module (submodule)"),
        ("git update-index --add --cacheinfo 160000,$(printf %040d 2),m", "m (submodule)"),
        ("echo fine > fine.txt; ln -s /etc/passwd link", "link (symlink)"),
    ],
)
def test_a_patch_that_agent_microbox_would_refuse_gets_no_branch(
    tmp_path: Path, repository: Path, change: str, named: str
) -> None:
    start = with_workflow_symlink_and_submodule(repository)
    git(repository, "clone", "--quiet", str(repository), str(tmp_path / "scratch"))
    # The submodule entries are only in the index.
    script = f"git add --all; {change}; git add --all --force -- ':!module' ':!m'"
    subprocess.run(["sh", "-ec", script], cwd=tmp_path / "scratch", check=True)  # noqa: S603, S607
    patch = git(
        tmp_path / "scratch", "diff", "--cached", "--binary", "--ignore-submodules=none", "HEAD"
    )
    assert patch
    before = snapshot(repository)

    code, out, err = Service(start, patch).branch(repository, "--accept-failed-checks")

    assert (code, out) == (2, "")
    assert named in err
    assert "fine.txt" not in err
    assert changed(before, snapshot(repository)) == set()


def test_symlinks_and_workflows_of_the_start_commit_do_not_matter(
    tmp_path: Path, repository: Path
) -> None:
    start = with_workflow_symlink_and_submodule(repository)
    change = "rm old-link; echo x > .github/notes.md; echo x > workflows; echo x >> tool.sh"
    patch = patch_with(repository, tmp_path / "scratch", change)

    code, _, err = Service(start, patch).branch(repository, "--branch", "agent")

    assert code == 0, err
    assert text(repository, "ls-tree", "agent", "module").startswith("160000")
    assert text(repository, "ls-tree", "agent", "old-link") == ""


def with_workflow_symlink_and_submodule(repository: Path) -> str:
    (repository / ".github" / "workflows").mkdir(parents=True)
    (repository / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (repository / "old-link").symlink_to("tool.sh")
    (repository / ".gitmodules").write_text(
        '[submodule "m"]\n\tpath = module\n\turl = ./module\n\tignore = all\n'
    )
    (repository / "module").mkdir()
    git(repository, "add", "--all")
    git(repository, "update-index", "--add", "--cacheinfo", f"160000,{1:040d},module")
    git(repository, "commit", "--quiet", "--message", "change")
    return text(repository, "rev-parse", "HEAD")


FAILED = [
    [{"name": "test", "result": "failed"}, {"name": "lint", "result": "passed"}],
    [{"name": "test", "result": "a result of a later version"}],
    [{"name": "test"}],
    ["test"],
    "failed",
]


@pytest.mark.parametrize("checks", FAILED)
def test_a_patch_whose_checks_failed_needs_an_explicit_confirmation(
    repository: Path, checks: object
) -> None:
    start = text(repository, "rev-parse", "HEAD")
    service = Service(start, file_patch("new.txt"), checks=checks)

    code, out, err = service.branch(repository, "--branch", "agent")

    assert (code, out) == (2, "")
    assert "--accept-failed-checks" in err
    assert text(repository, "branch", "--list", "agent") == ""

    code, _, err = service.branch(repository, "--branch", "agent", "--accept-failed-checks")

    assert code == 0, err
    # The mark stays with the patch.
    assert "Checks: passed" not in err
    assert "\nChecks: " in text(repository, "log", "-1", "--format=%B", "agent")


@pytest.mark.parametrize(
    ("command", "result", "said"),
    [("grep -q agent new.txt", "passed", "Checks: passed"), ("exit 3", "failed", '"tests"')],
)
def test_the_services_own_check_results_decide_whether_a_patch_needs_it(
    client: TestClient, repository: Path, command: str, result: str, said: str
) -> None:
    (repository / ".amp.toml").write_text(f'[checks]\ntests = "{command}"\n')
    commit(repository)
    out, err = io.StringIO(), io.StringIO()
    task = ("--repository", str(repository), "--task", "echo agent > new.txt")
    ran = main(["run", "--agent", "scripted", *task], client=client, out=out, err=err)
    run = json.loads(out.getvalue())
    assert [check["result"] for check in run["checks"]] == [result], err.getvalue()
    assert ran == (0 if result == "passed" else 20)
    branch = (run["run_id"], "--repository", str(repository), "--branch", "agent")

    code, _, shown = amp_branch(client, *branch)

    assert code == (0 if result == "passed" else 2)
    assert said in shown
    if result != "passed":
        code, _, shown = amp_branch(client, *branch, "--accept-failed-checks")
        assert code == 0, shown
    assert said in text(repository, "log", "-1", "--format=%B", "agent")


@pytest.mark.parametrize(
    ("checks", "said"), [([{"name": "test", "result": "passed"}], "passed"), ([], "none ran")]
)
def test_a_patch_whose_checks_did_not_fail_needs_none(
    repository: Path, checks: object, said: str
) -> None:
    start = text(repository, "rev-parse", "HEAD")

    code, _, err = Service(start, file_patch("new.txt"), checks=checks).branch(repository)

    assert code == 0, err
    assert f"Checks: {said}" in err


def test_an_existing_branch_is_never_moved(tmp_path: Path, repository: Path) -> None:
    start = text(repository, "rev-parse", "HEAD")
    git(repository, "branch", "taken")
    # Branches without a commit are somebody's current branch all the same.
    git(repository, "worktree", "add", "--quiet", "--detach", str(tmp_path / "linked"))
    git(tmp_path / "linked", "switch", "--quiet", "--orphan", "unborn")
    git(repository, "symbolic-ref", "refs/heads/pointer", "refs/heads/target")
    refs = text(repository, "for-each-ref")
    service = Service(start, file_patch("new.txt"))

    for name in ("taken", "main", "unborn", "pointer"):
        code, _, err = service.branch(repository, "--branch", name)
        assert code == 2
        assert f"already has a branch '{name}'" in err
        assert "--branch" in err
    code, _, err = service.branch(repository, "--branch", "taken/below")
    assert code == 2
    assert "refs/heads/taken" in err

    assert text(repository, "for-each-ref") == refs
    assert text(repository, "branch", "--list", "target") == ""


@pytest.mark.parametrize("name", ["-d", "HEAD", "a..b", "@{-1}", "a b", "a.lock", "x\n"])
def test_a_name_that_is_no_branch_name_is_refused(repository: Path, name: str) -> None:
    start = text(repository, "rev-parse", "HEAD")

    code, _, err = Service(start, file_patch("new.txt")).branch(repository, f"--branch={name}")

    assert code == 2
    assert "is not a valid branch name" in err


def test_a_repository_without_the_start_commit_is_named(tmp_path: Path, repository: Path) -> None:
    start = "0123456789abcdef0123456789abcdef01234567"
    service = Service(start, file_patch("new.txt"))

    code, _, err = service.branch(repository)
    assert code == 2
    assert f"does not have the run's start commit {start}" in err
    assert "--repository" in err

    empty = tmp_path / "empty"
    empty.mkdir()
    code, _, err = service.branch(empty)
    assert code == 2
    assert "not a git repository" in err

    code, _, err = service.branch(tmp_path / "missing")
    assert code == 2
    assert "is not a directory" in err


@pytest.mark.parametrize(
    ("fields", "patch", "said"),
    [
        ({"status": "running"}, None, "has not ended yet"),
        ({"status": "agent_failed"}, None, "has no patch (status: agent_failed)"),
        ({"base_commit": "--output=x"}, b"x", "names no commit"),
    ],
)
def test_a_run_without_a_patch_to_take_says_so(
    repository: Path, fields: dict[str, object], patch: bytes | None, said: str
) -> None:
    code, _, err = Service("0" * 40, patch, **fields).branch(repository)

    assert code == 2
    assert said in err


def test_a_run_that_did_not_succeed_is_named_but_its_patch_can_be_used(repository: Path) -> None:
    start = text(repository, "rev-parse", "HEAD")

    code, _, err = Service(start, file_patch("a"), status="agent_failed").branch(repository)

    assert code == 0
    assert "did not succeed (status: agent_failed)" in err


def test_an_id_that_is_no_run_id_is_not_asked_for(client: TestClient) -> None:
    for run_id in ("../kill", "x", f"{RUN_ID}/outputs/patch"):
        code, _, err = amp_branch(client, run_id)
        assert (code, "is not a run id" in err) == (2, True)
    code, _, err = amp_branch(client, RUN_ID)
    assert code == 2
    assert "run" in err


def test_a_developer_without_a_name_is_told(
    repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(repository, "config", "--unset", "user.name")
    git(repository, "config", "--unset", "user.email")
    git(repository, "config", "user.useConfigOnly", "true")
    monkeypatch.delenv("EMAIL", raising=False)
    start = text(repository, "rev-parse", "HEAD")

    code, _, err = Service(start, file_patch("a")).branch(repository)

    assert code == 2
    assert "user.name" in err


def test_it_works_from_a_shallow_a_bare_and_a_linked_repository(
    tmp_path: Path, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repository / "more.txt").write_text("more\n")
    start = commit(repository)
    git(tmp_path, "clone", "--quiet", "--depth=1", repository.as_uri(), "shallow")
    git(tmp_path, "clone", "--quiet", "--bare", str(repository), "bare")
    git(repository, "worktree", "add", "--quiet", "--detach", str(tmp_path / "linked"))
    # As in a hook of another repository: not what the developer named.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "other-index"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Dev")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "dev@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Dev")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "dev@example.invalid")

    for path in ("shallow", "bare", "linked", "repository/src"):
        name = f"from-{path.replace('/', '-')}"
        code, _, err = Service(start, file_patch("a")).branch(tmp_path / path, "--branch", name)
        assert code == 0, err

    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_INDEX_FILE")
    for path in ("shallow", "bare", "linked", "repository"):
        git(tmp_path / path, "fsck", "--strict")
    assert not (tmp_path / "other").exists()
