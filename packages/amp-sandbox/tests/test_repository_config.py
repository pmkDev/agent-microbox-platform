"""The repository config (T1): what ``.amp.toml`` may say, and that it is read from the start
commit only."""

import subprocess
from pathlib import Path

import pytest
from amp_sandbox.backend import Check
from amp_sandbox.repository_config import (
    EXAMPLE,
    MAX_CONFIG_BYTES,
    BoxLimit,
    RepositoryConfig,
    RepositoryConfigError,
    Toolchain,
    parse_repository_config,
    read_lockfiles,
    read_microbox_policy,
    read_repository_config,
    with_microbox_policy,
)
from amp_sandbox.testing.contract import commit_all, git


def refusal(text: str) -> str:
    with pytest.raises(RepositoryConfigError) as refused:
        parse_repository_config(text)
    return str(refused.value)


def test_the_example_names_a_toolchain_with_its_exact_version_and_a_check() -> None:
    config = parse_repository_config(EXAMPLE)

    assert config.toolchains == (Toolchain("python", "3.13.18"),)
    assert config.checks == (Check("test", "python3 -m unittest"),)


def test_toolchains_combine_and_a_limit_is_raised_with_a_reason() -> None:
    config = parse_repository_config(
        "[toolchains]\n"
        'python = "3.13.18"\n'
        'rust = "1.97.0"\n'
        "[limits]\n"
        'memory_mib = { value = 8192, reason = "linking needs it" }\n'
        "vcpus = 1\n"
    )

    assert [str(toolchain) for toolchain in config.toolchains] == ["python@3.13.18", "rust@1.97.0"]
    assert config.limits == (
        BoxLimit("memory_mib", 8192, "linking needs it"),
        BoxLimit("vcpus", 1, None),
    )


def test_lockfiles_are_named_by_their_paths_from_the_root() -> None:
    config = parse_repository_config(
        'lockfiles = ["uv.lock", "web/package-lock.json", "tools/a/Cargo.lock"]\n'
        '[toolchains]\npython = "3.13.18"\nnode = "22.24.0"\nrust = "1.97.0"\n'
    )

    assert config.lockfiles == ("uv.lock", "web/package-lock.json", "tools/a/Cargo.lock")


@pytest.mark.parametrize(
    ("lockfiles", "said"),
    [
        ('"uv.lock"', "must be a list"),
        ('["../uv.lock"]', "not a plain path"),
        ('["/etc/uv.lock"]', "not a plain path"),
        ('["a//uv.lock"]', "not a plain path"),
        ('["a\\\\uv.lock"]', "not a plain path"),
        ('["a\\nb/uv.lock"]', "not a plain path"),
        ("[1]", "not a plain path"),
        ('["poetry.lock"]', "AMP reads uv.lock, package-lock.json, Cargo.lock"),
        ('["Cargo.lock"]', "need `toolchains.rust`"),
        ('["uv.lock", "uv.lock"]', "twice"),
        ('["uv.lock", "a/uv.lock"]', "one uv.lock only"),
    ],
)
def test_lockfiles_that_cannot_be_honoured_are_refused(lockfiles: str, said: str) -> None:
    message = refusal(f'lockfiles = {lockfiles}\n[toolchains]\npython = "3.13.18"\n')

    assert said in message
    assert "\n" not in message


def test_an_empty_file_asks_for_nothing() -> None:
    assert parse_repository_config("# nothing yet\n") == RepositoryConfig()


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('image = "mine"\n', "unknown key `image`"),
        ("[toolchain]\n", "unknown key `toolchain`"),
        ("[limits]\nparallel_boxes = 2\n", "unknown key `limits.parallel_boxes`"),
        (
            '[limits]\nvcpus = { value = 4, reason = "r", why = "x" }\n',
            "unknown key `limits.vcpus.why`",
        ),
    ],
)
def test_an_unknown_key_is_an_error(text: str, said: str) -> None:
    assert said in refusal(text)


def test_the_reserved_key_for_scripts_online_is_refused_with_an_explanation() -> None:
    said = refusal(
        '[packages]\nonline_scripts = [{ name = "esbuild", reason = "downloads its binary" }]\n'
    )

    assert "`packages` is reserved" in said
    assert "run their scripts online" in said
    assert "no package does" in said


def test_keys_of_features_that_do_not_exist_yet_say_so() -> None:
    said = refusal('[limits]\nwall_clock = { value = "60m", reason = "slow" }\n')
    assert "`limits.wall_clock` is reserved" in said


@pytest.mark.parametrize(
    "limit",
    [
        "memory_mib = 8192",
        "memory_mib = { value = 8192 }",
        'memory_mib = { value = 8192, reason = "" }',
        'memory_mib = { value = 8192, reason = " " }',
        "disk_mib = 5121",
        "vcpus = 3",
    ],
)
def test_a_limit_is_raised_only_with_a_reason(limit: str) -> None:
    said = refusal(f"[limits]\n{limit}\n")

    assert "needs a reason" in said
    assert "default" in said


@pytest.mark.parametrize(
    "limit", ["memory_mib = 0", "memory_mib = -1", "memory_mib = true", 'memory_mib = "8 GiB"',
              "memory_mib = 1.5", "memory_mib = []", 'memory_mib = { reason = "r" }',
              'memory_mib = { value = 8192, reason = 1 }']
)  # fmt: skip
def test_a_limit_is_a_positive_number(limit: str) -> None:
    assert "limits.memory_mib" in refusal(f"[limits]\n{limit}\n")


@pytest.mark.parametrize(
    "toolchain",
    [
        'python = ""',
        "python = 3.13",
        'python = "latest version"',
        'python = "3.13.18 --image x"',
        'python = "../3.13"',
        'python = "3..13"',
        'python = "-3"',
        'Python = "3.13.18"',
        '"--image" = "3"',
        'python = { version = "3.13.18", digest = "sha256:00" }',
        f'python = "{"1" * 65}"',
        'python = "3.13.18\\n"',
    ],
)
def test_a_toolchain_is_a_name_and_one_exact_version(toolchain: str) -> None:
    assert "toolchains." in refusal(f"[toolchains]\n{toolchain}\n")


def test_checks_keep_their_order_and_their_commands_as_written() -> None:
    config = parse_repository_config(
        "[checks]\nunit_tests = 'cargo test --locked'\nlint = \"a && b\\nc\"\n"
    )

    assert config.checks == (
        Check("unit_tests", "cargo test --locked"),
        Check("lint", "a && b\nc"),
    )


@pytest.mark.parametrize(
    "check",
    [
        'test = ""',
        'test = " "',
        "test = 1",
        'test = ["cargo", "test"]',
        'test = { command = "cargo test" }',
        'test = "a\\u0000b"',
        f'test = "{"x" * 4097}"',
        'Test = "true"',
        '"" = "true"',
        '"a b" = "true"',
        '"--x" = "true"',
        f'{"x" * 65} = "true"',
    ],
)
def test_a_check_is_a_name_and_one_command(check: str) -> None:
    assert "checks." in refusal(f"[checks]\n{check}\n")


def test_the_number_of_checks_is_limited() -> None:
    checks = [f'c{number} = "true"\n' for number in range(21)]

    assert len(parse_repository_config("[checks]\n" + "".join(checks[:20])).checks) == 20
    assert "at most 20" in refusal("[checks]\n" + "".join(checks))


@pytest.mark.parametrize(
    "text", ["toolchains = 1", "checks = 1", "[toolchains", "a = " + "[" * 5000, "x = \x00"]
)
def test_what_is_not_such_a_toml_file_is_refused(text: str) -> None:
    assert refusal(text)


@pytest.mark.parametrize("number", ["9" * 5000, "0x" + "f" * 5000], ids=["decimal", "hex"])
@pytest.mark.parametrize(
    "entry",
    [
        "[limits]\nvcpus = {}",
        '[limits]\nvcpus = {{ value = {}, reason = "r" }}',
        "[toolchains]\npython = {}",
        "[toolchains]\npython = [{}]",
    ],
)
def test_an_endless_number_is_refused_like_any_mistake(entry: str, number: str) -> None:
    """Python turns no decimal number of more than 4300 digits into an integer, nor a larger
    one back into text; either is a plain ValueError."""
    said = refusal(entry.format(number))

    assert len(said) < 300


def test_no_text_of_the_file_can_forge_a_line_of_a_message() -> None:
    assert "\n" not in refusal('"a\\n[done]" = 1\n')


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "README.md").write_text("hello\n")
    return repo


def test_the_config_is_the_start_commits_not_the_working_trees(repo: Path) -> None:
    (repo / ".amp.toml").write_text('[toolchains]\npython = "3.13.18"\n')
    commit = commit_all(repo, "config")
    (repo / ".amp.toml").write_text('[toolchains]\nrust = "1.97.0"\n')
    commit_all(repo, "another")
    (repo / ".amp.toml").write_text("not = [toml")

    config = read_repository_config(repo / ".git", commit)

    assert config == RepositoryConfig(toolchains=(Toolchain("python", "3.13.18"),))


def test_a_repository_without_the_file_has_no_config(repo: Path) -> None:
    (repo / "sub").mkdir()
    (repo / "sub" / ".amp.toml").write_text("only the root counts")
    assert read_repository_config(repo / ".git", commit_all(repo, "none")) is None


def test_a_link_or_a_directory_is_no_config(repo: Path) -> None:
    (repo / ".amp.toml").symlink_to("README.md")
    link = commit_all(repo, "link")
    (repo / ".amp.toml").unlink()
    (repo / ".amp.toml").mkdir()
    (repo / ".amp.toml" / "x").write_text("")
    directory = commit_all(repo, "directory")

    for commit in (link, directory):
        with pytest.raises(RepositoryConfigError, match="must be a regular file"):
            read_repository_config(repo / ".git", commit)


def test_a_huge_or_binary_file_is_refused(repo: Path) -> None:
    (repo / ".amp.toml").write_text("#" * (MAX_CONFIG_BYTES + 1))
    huge = commit_all(repo, "huge")
    (repo / ".amp.toml").write_bytes(b"\xff\xfe")
    binary = commit_all(repo, "binary")

    with pytest.raises(RepositoryConfigError, match="larger than"):
        read_repository_config(repo / ".git", huge)
    with pytest.raises(RepositoryConfigError, match="UTF-8"):
        read_repository_config(repo / ".git", binary)


def test_a_commit_that_git_cannot_read_is_no_missing_config(repo: Path) -> None:
    commit_all(repo, "one")
    from amp_sandbox.workspace import GitError

    with pytest.raises(GitError):
        read_repository_config(repo / ".git", "0" * 40)


def test_the_callers_git_configuration_does_not_matter(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (repo / ".amp.toml").write_text(EXAMPLE)
    commit = commit_all(repo, "config")
    other = tmp_path / "other"
    subprocess.run(["git", "init", "--quiet", str(other)], check=True)  # noqa: S603, S607
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    assert read_repository_config(repo / ".git", commit) is not None


def test_the_lockfiles_have_one_limit_together(repo: Path) -> None:
    """One blob under many names costs a repository nothing, and the reader each time."""
    paths = [f"{number}/package-lock.json" for number in range(16)]
    for path in paths:
        (repo / path).parent.mkdir()
        (repo / path).write_text(" " * 100)
    commit = commit_all(repo, "lockfiles")

    def read(count: int) -> dict[str, bytes]:
        config = RepositoryConfig(lockfiles=tuple(paths[:count]))
        return read_lockfiles(repo / ".git", commit, config, max_bytes=1000)

    assert len(read(10)) == 10
    with pytest.raises(RepositoryConfigError, match=r"`lockfiles`.* together .*1000 bytes"):
        read(16)


# --- agent-microbox's own project policy --------------------------------------------------


def test_the_microbox_policy_is_the_start_commits_not_the_working_trees(repo: Path) -> None:
    (repo / ".microbox.toml").write_text("[hooks]\n")
    hooks = commit_all(repo, "hooks")
    (repo / ".microbox.toml").write_text("[limits]\nvcpus = 1\n")
    limits = commit_all(repo, "limits")
    (repo / ".microbox.toml").unlink()
    none = commit_all(repo, "none")

    with pytest.raises(RepositoryConfigError, match="`hooks` is refused"):
        read_microbox_policy(repo / ".git", hooks)
    assert read_microbox_policy(repo / ".git", limits).sets_limits
    assert not read_microbox_policy(repo / ".git", none).sets_limits


@pytest.mark.parametrize(
    ("policy", "said"),
    [
        ("[limits]\npatch_bytes = 1000\n", "`limits.patch_bytes` does not hold in lite mode"),
        ('[limits]\nidle = "5m"\n', "`limits.idle` does not hold"),
        ("[limits]\nmemroy_mib = 512\n", "`limits.memroy_mib` does not hold"),
        ('[limits]\nvcpus = { value = 9, reason = "many" }\n', "`limits.vcpus` = 9 is more"),
        ("[limits]\nvcpus = 4\n", "limits.vcpus"),
        ("limits = 5\n", "must be tables"),
        ("toolchains = 5\n", "must be tables"),
        ('[toolchains]\npython = "3.13.18"\n', "`toolchains.python` must have a `version`"),
        ('[toolchains.python]\nversion = "3.13.18"\nimage = "x"\n', "`toolchains.python` must"),
    ],
)
def test_where_microbox_does_not_read_its_policy_nothing_in_it_is_ignored(
    repo: Path, policy: str, said: str
) -> None:
    (repo / ".microbox.toml").write_text(policy)
    commit = commit_all(repo, "policy")

    with pytest.raises(RepositoryConfigError) as refused:
        with_microbox_policy(RepositoryConfig(), repo / ".git", commit, {"vcpus": 8})

    assert str(refused.value).startswith(".microbox.toml: ")
    assert ".amp.toml" not in str(refused.value)
    assert said in str(refused.value)


def test_a_microbox_policy_gives_the_box_its_size_and_toolchains(repo: Path) -> None:
    (repo / ".microbox.toml").write_text(
        '[limits]\nvcpus = 1\npatch_bytes = 9\n[toolchains.node]\nversion = "22.24.0"\n'
    )
    commit = commit_all(repo, "policy")

    # In full mode microbox reads it too, and enforces the rest of it.
    config = with_microbox_policy(RepositoryConfig(), repo / ".git", commit)

    assert [str(toolchain) for toolchain in config.toolchains] == ["node@22.24.0"]
    assert [(limit.name, limit.value) for limit in config.limits] == [("vcpus", 1)]


def test_a_microbox_policy_that_is_no_text_file_is_refused(repo: Path) -> None:
    file = repo / ".microbox.toml"
    file.symlink_to("README.md")
    link = commit_all(repo, "link")
    file.unlink()
    file.mkdir()
    (file / "x").write_text("")
    directory = commit_all(repo, "directory")
    (file / "x").unlink()
    file.rmdir()
    file.write_bytes(b"[limits]\n# \xff\n")
    binary = commit_all(repo, "binary")

    for commit, said in ((link, "regular file"), (directory, "regular file"), (binary, "UTF-8")):
        with pytest.raises(RepositoryConfigError, match=f"^.microbox.toml: .*{said}"):
            read_microbox_policy(repo / ".git", commit)
