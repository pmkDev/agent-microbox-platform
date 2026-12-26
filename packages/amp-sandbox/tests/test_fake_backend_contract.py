"""The SandboxBackend contract suite against the fake backend (T1)."""

import contextlib
import dataclasses
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from amp_sandbox.backend import (
    AgentDefinition,
    BackendError,
    CheckStatus,
    RunRequest,
    RunStatus,
    SandboxBackend,
    SandboxGoneError,
)
from amp_sandbox.checks import run_checks
from amp_sandbox.fake import FakeBackend
from amp_sandbox.repository_config import CONFIG_NAME, Toolchain
from amp_sandbox.run import execute_run, with_packages
from amp_sandbox.testing.contract import (
    BackendConfig,
    MakeBackend,
    RepositoryConfigContract,
    Workspace,
    commit_all,
    commit_large_similar_files,
)
from amp_sandbox.testing.packages_contract import (
    INICONFIG_URL,
    PackageHashes,
    PackagesContract,
    config,
    rust_project,
)
from amp_sandbox.testing.registry import STAND_INS, Answer, Registry, archive, integrity, sha256


class TestFakeBackend(RepositoryConfigContract):
    # Its box is a directory: what is above the workspace in it, git's data included.
    box_root = ".."
    checks_limit_s = 4.0

    @pytest.fixture
    def make_backend(self, tmp_path_factory: pytest.TempPathFactory) -> MakeBackend:
        def make(config: BackendConfig) -> FakeBackend:
            return FakeBackend(
                model_credential=config.model_credential,
                wall_clock_limit_s=config.wall_clock_limit_s,
                toolchains={
                    Toolchain("python", version): stand_in(tmp_path_factory, version)
                    for version in ("3.12.0", "3.13.18")
                },
            )

        return make


@pytest.mark.parametrize("end", ["stop", "destroy", "limit"])
def test_a_box_that_ends_takes_the_process_groups_of_its_task_with_it(
    tmp_path: Path, end: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)  # noqa: S603, S607
    (repo / "README.md").write_text("hello\n")
    limit_s = 2.0 if end == "limit" else 30.0
    backend = FakeBackend(
        model_credential="dummy-planted-credential-0000", wall_clock_limit_s=limit_s
    )
    # `timeout` makes a group of its own, as it does around the installation of the packages.
    pid = tmp_path / "pid"
    task = f"timeout 60 sh -c 'echo $$ > {pid}; sleep 60; true'"
    request = RunRequest(
        run_id="run-1",
        agent=AgentDefinition("contract-agent", "none", ("offline",), "none"),
        workspace_repository=repo.as_uri(),
        base_commit=commit_all(repo, "start"),
        task=task,
    )
    sandbox = backend.start(request)
    if end != "limit":
        threading.Timer(1.0, getattr(backend, end), args=(sandbox,)).start()

    with contextlib.suppress(SandboxGoneError):
        backend.exec(sandbox)

    process = Path("/proc", pid.read_text().strip(), "stat")
    until = time.monotonic() + 5
    while (runs := _runs(process)) and time.monotonic() < until:
        time.sleep(0.05)
    backend.destroy(sandbox)
    assert not runs


def _runs(stat: Path) -> bool:
    """Whether the process is there, and no zombie."""
    try:
        return stat.read_text().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def stand_in(directories: pytest.TempPathFactory, version: str) -> Path:
    """A directory of programs that says it is Python ``version``."""
    programs = directories.mktemp("toolchain")
    python = programs / "python3"
    python.write_text(f"#!/bin/sh\necho Python {version}\n")
    python.chmod(0o755)
    return programs


class TestFakeBackendPackages(PackagesContract):
    """With the real pip, npm and cargo of this machine, and a registry on it."""

    packages = PackageHashes(
        iniconfig=sha256(STAND_INS["iniconfig"]),
        ms=integrity(STAND_INS["ms"]),
        esbuild=integrity(STAND_INS["esbuild"]),
        itoa=sha256(STAND_INS["itoa"]),
    )

    @pytest.fixture
    def registry(self, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Registry]:
        with Registry(tmp_path_factory.mktemp("registry")).serving() as registry:
            registry.answers = {
                INICONFIG_URL: Answer(STAND_INS["iniconfig"]),
                "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz": Answer(STAND_INS["ms"]),
                "https://registry.npmjs.org/esbuild/-/esbuild-0.8.57.tgz": Answer(
                    STAND_INS["esbuild"]
                ),
                "https://static.crates.io/crates/itoa/itoa-1.0.19.crate": Answer(STAND_INS["itoa"]),
            }
            yield registry

    @pytest.fixture
    def make_backend(self, registry: Registry) -> MakeBackend:
        def make(config: BackendConfig) -> FakeBackend:
            return FakeBackend(
                model_credential=config.model_credential,
                wall_clock_limit_s=120.0,
                toolchains={
                    Toolchain("python", "3.13.18"): Path(sys.base_prefix) / "bin",
                    Toolchain("node", "22.24.0"): node_programs(),
                    Toolchain("rust", "1.97.0"): rust_programs(),
                },
                downloads=registry.downloads(),
            )

        return make

    def test_checks_that_cannot_have_the_packages_say_why(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        files = self.projects()["node"]
        files[CONFIG_NAME] = config("node", checks={"first": "true", "second": "true"})
        # The lockfile no longer fits: npm refuses it.
        change = 'printf \'{"name":"web","dependencies":{"ms":"1.0.0"}}\' > web/package.json'

        outputs, results = self.work(backend, self.commit(tmp_path / "repo", files), change)

        assert outputs.summary.status is RunStatus.SUCCEEDED
        assert [result.status for result in results] == [CheckStatus.ERROR] * 2
        assert all("could not be installed" in (result.error or "") for result in results)

    def test_checks_whose_time_the_installation_uses_up_are_timed_out(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        workspace = self.slowly_installed(tmp_path / "repo", at_once=False)
        request = self.request(workspace, "echo > web/slow")
        with with_packages(backend, request) as with_them:
            outputs = execute_run(backend, with_them)
            assert outputs.patch, outputs.summary

            short = dataclasses.replace(with_them, time_limit_s=12.0)
            [result] = run_checks(backend, short, outputs.patch, outputs.checks)

        assert (result.status, result.exit_code) == (CheckStatus.TIMED_OUT, None), result
        assert re.search(r"not started: .* installed within the \d+ seconds", result.error or "")

    def test_a_crate_whose_build_script_fails_offline_is_named(
        self, backend: SandboxBackend, registry: Registry, tmp_path: Path
    ) -> None:
        manifest = '[package]\nname = "itoa"\nversion = "1.0.19"\nedition = "2021"\n'
        script = 'fn main() { eprintln!("no internet"); std::process::exit(1) }\n'
        crate = archive(
            "itoa-1.0.19", {"Cargo.toml": manifest, "build.rs": script, "src/lib.rs": ""}
        )
        [url] = [url for url in registry.answers if url.endswith(".crate")]
        registry.answers[url] = Answer(crate)
        files = {**rust_project(sha256(crate)), CONFIG_NAME: config("rust")}

        outputs = self.rejected(
            backend, self.commit(tmp_path / "repo", files), "cd native && cargo build"
        )

        error = outputs.summary.error or ""
        assert "the package itoa 1.0.19 could not be installed offline" in error
        assert "no internet" in error

    def test_a_repository_with_large_similar_files_runs_unless_it_has_lockfiles(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        self.commit(repo, {"README.md": "large\n"})
        plain = Workspace(repo.as_uri(), commit_large_similar_files(repo))
        for path, text in {**self.projects()["python"], CONFIG_NAME: config("python")}.items():
            (repo / path).write_text(text)
        locked = Workspace(repo.as_uri(), commit_all(repo, "lockfile"))

        outputs, _ = self.work(backend, plain, "true")

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        with pytest.raises(BackendError, match=r"were not fetched.*64 MiB"):
            self.work(backend, locked, "true")

    def test_the_packages_are_gone_after_the_run(
        self, backend: SandboxBackend, registry: Registry, tmp_path: Path
    ) -> None:
        files = {**self.projects()["python"], CONFIG_NAME: config("python")}
        request = self.request(self.commit(tmp_path / "repo", files), "true")

        def fetched() -> set[Path]:
            return set(Path(tempfile.gettempdir()).glob("amp-fake-packages-*"))

        before = fetched()
        with contextlib.suppress(KeyboardInterrupt), with_packages(backend, request):
            assert fetched() - before
            raise KeyboardInterrupt

        assert fetched() <= before
        # The lockfile's file and nothing else.
        assert registry.requests == [INICONFIG_URL]

    def test_a_stopped_run_ends_its_fetch(self, backend: SandboxBackend, tmp_path: Path) -> None:
        files = {**self.projects()["python"], CONFIG_NAME: config("python")}
        request = self.request(self.commit(tmp_path / "repo", files), "true")
        request.stopped.set()

        with pytest.raises(SandboxGoneError):
            backend.fetch_packages(request)


def node_programs() -> Path:
    node = shutil.which("node")
    assert node, "the packages contract needs node and npm"
    return Path(node).resolve().parent


def rust_programs() -> Path:
    """The toolchain itself: rustup's stand-ins look for it in the user's home, which a box has
    not."""
    done = subprocess.run(
        ["rustc", "--print", "sysroot"],  # noqa: S607
        cwd=os.path.dirname(__file__),
        check=True,
        capture_output=True,
        text=True,
    )
    return Path(done.stdout.strip()) / "bin"
