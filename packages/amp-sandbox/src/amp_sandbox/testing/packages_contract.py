"""The contract cases of a backend that brings a repository's locked packages into its boxes
(ADR-0020). They need ``python@3.13.18``, ``node@22.24.0`` and ``rust@1.97.0`` on offer.

The projects use four real packages. A backend that fetches from the real registries runs the
cases as they are; one with a registry of its own overrides ``packages`` with the hashes of its
stand-ins (:mod:`amp_sandbox.testing.registry`), which behave the same.
"""

import dataclasses
import json
import time
from collections.abc import Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

import pytest

from amp_sandbox.backend import (
    BackendError,
    CheckResult,
    CheckStatus,
    RunOutputs,
    RunRefusedError,
    RunStatus,
    SandboxBackend,
)
from amp_sandbox.checks import run_checks
from amp_sandbox.repository_config import CONFIG_NAME
from amp_sandbox.run import execute_run, with_packages
from amp_sandbox.testing.contract import (
    BackendCases,
    Workspace,
    commit_all,
    git,
    parse_events,
)
from amp_sandbox.testing.registry import STAND_INS, Answer, Registry, integrity, sha256


@dataclasses.dataclass(frozen=True)
class PackageHashes:
    """What the lockfiles say about iniconfig 2.3.1, ms 2.1.3, esbuild 0.8.57 and itoa 1.0.19:
    a SHA-256, two integrity values and a SHA-256."""

    iniconfig: str
    ms: str
    esbuild: str
    itoa: str


REAL_HASHES = PackageHashes(
    iniconfig="9121e2c1fdb355232495be3194c8dfe87ccc2d5dee45947b78e68f499790d7a7",
    ms="sha512-6FlzubTLZG3J2a/NVCAleEhjzq5oxgHyaCU9yYXvcLsvoVaHJq/s5xXI6/XXP6tz7R9xAOtHnSO/tXtF3WRTlA==",
    # Its postinstall script asks registry.npmjs.org for another package, and fails without.
    esbuild="sha512-j02SFrUwFTRUqiY0Kjplwjm1psuzO1d6AjaXKuOR9hrY0HuPsT6sV42B6myW34h1q4CRy+Y3g4RU/cGJeI/nNA==",
    itoa="3bd1574e617a9a6c1f8f8181bd7e841e1f20e4277607ef28945765188d6284d4",
)
INICONFIG_URL = (
    "https://files.pythonhosted.org/packages/56/43/"
    "4ca9e49d27a1fcf6bece6f6aec0ea46bb9112489b93d4b688fb415457bdb/iniconfig-2.3.1-py3-none-any.whl"
)
#: What the projects' lockfiles say when their packages come from :func:`stand_in_registry`.
STAND_IN_HASHES = PackageHashes(
    iniconfig=sha256(STAND_INS["iniconfig"]),
    ms=integrity(STAND_INS["ms"]),
    esbuild=integrity(STAND_INS["esbuild"]),
    itoa=sha256(STAND_INS["itoa"]),
)
_TOOLCHAINS = {"python": "3.13.18", "node": "22.24.0", "rust": "1.97.0"}
_LOCKFILES = {
    "python": "uv.lock",
    "node": "web/package-lock.json",
    "rust": "native/Cargo.lock",
}
#: Uses the locked package of each language.
USE = {
    "python": "python3 -c 'import iniconfig; print(iniconfig.IniConfig.__name__)'",
    "node": """(cd web && node -e 'console.log(require("ms")("7s"))')""",
    "rust": "(cd native && cargo run --quiet)",
}


@contextmanager
def stand_in_registry(directory: Path) -> Generator[Registry]:
    """A registry on this machine that has a stand-in for each package of the projects."""
    with Registry(directory).serving() as registry:
        registry.answers = {
            INICONFIG_URL: Answer(STAND_INS["iniconfig"]),
            "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz": Answer(STAND_INS["ms"]),
            "https://registry.npmjs.org/esbuild/-/esbuild-0.8.57.tgz": Answer(STAND_INS["esbuild"]),
            "https://static.crates.io/crates/itoa/itoa-1.0.19.crate": Answer(STAND_INS["itoa"]),
        }
        yield registry


def python_project(iniconfig: str) -> dict[str, str]:
    return {
        "pyproject.toml": '[project]\nname = "app"\nversion = "0"\ndependencies = ["iniconfig"]\n',
        "uv.lock": f"""
version = 1
revision = 3
requires-python = ">=3.13"

[[package]]
name = "app"
version = "0"
source = {{ virtual = "." }}
dependencies = [{{ name = "iniconfig" }}]

[[package]]
name = "iniconfig"
version = "2.3.1"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "{INICONFIG_URL}", hash = "sha256:{iniconfig}" }}]
""",
    }


def node_project(name: str, version: str, integrity: str) -> dict[str, str]:
    wanted = {"name": "web", "version": "0.0.0", "dependencies": {name: version}}
    package = {
        "version": version,
        "resolved": f"https://registry.npmjs.org/{name}/-/{name}-{version}.tgz",
        "integrity": integrity,
        **({"hasInstallScript": True} if name == "esbuild" else {}),
    }
    lock = {
        "name": "web",
        "version": "0.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {"": wanted, f"node_modules/{name}": package},
    }
    return {
        "web/package.json": json.dumps(wanted),
        "web/package-lock.json": json.dumps(lock),
        ".gitignore": "node_modules/\ntarget/\n",
    }


def rust_project(itoa: str) -> dict[str, str]:
    return {
        "native/Cargo.toml": '[package]\nname = "native"\nversion = "0.0.0"\nedition = "2024"\n\n'
        '[dependencies]\nitoa = "=1.0.19"\n',
        # As cargo writes it, or it would be written anew.
        "native/Cargo.lock": f"""\
# This file is automatically @generated by Cargo.
# It is not intended for manual editing.
version = 4

[[package]]
name = "itoa"
version = "1.0.19"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{itoa}"

[[package]]
name = "native"
version = "0.0.0"
dependencies = [
 "itoa",
]
""",
        "native/src/main.rs": "fn main() {\n"
        '    println!("{}", itoa::Buffer::new().format(4711u64));\n}\n',
        ".gitignore": "node_modules/\ntarget/\n",
    }


def config(*languages: str, checks: Mapping[str, str] | None = None) -> str:
    lockfiles = json.dumps([_LOCKFILES[language] for language in languages])
    lines = [f"lockfiles = {lockfiles}", "[toolchains]"]
    lines += [f'{language} = "{_TOOLCHAINS[language]}"' for language in languages]
    lines += ["[checks]", *(f"{name} = {json.dumps(run)}" for name, run in (checks or {}).items())]
    return "\n".join(lines) + "\n"


class PackagesContract(BackendCases):
    """The cases of a backend whose boxes get a repository's locked packages."""

    packages: ClassVar[PackageHashes] = REAL_HASHES

    def projects(self) -> dict[str, dict[str, str]]:
        return {
            "python": python_project(self.packages.iniconfig),
            "node": node_project("ms", "2.1.3", self.packages.ms),
            "rust": rust_project(self.packages.itoa),
        }

    def commit(self, repo: Path, files: Mapping[str, str]) -> Workspace:
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        for path, content in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(content)
        return Workspace(repo.as_uri(), commit_all(repo, "project"))

    def work(
        self, backend: SandboxBackend, workspace: Workspace, task: str
    ) -> tuple[RunOutputs, tuple[CheckResult, ...]]:
        """A run as a caller of the backend does it: the packages once, then the agent's box and
        the check box."""
        with with_packages(backend, self.request(workspace, task)) as request:
            outputs = execute_run(backend, request)
            results: tuple[CheckResult, ...] = ()
            if outputs.summary.status is RunStatus.SUCCEEDED:
                results = run_checks(backend, request, outputs.patch, outputs.checks)
        assert backend.live() == frozenset()
        return outputs, results

    def rejected(self, backend: SandboxBackend, workspace: Workspace, task: str) -> RunOutputs:
        """A run that ends because of a package."""
        outputs, _ = self.work(backend, workspace, task)
        assert outputs.summary.status is RunStatus.PACKAGES_REJECTED, outputs.summary
        assert outputs.patch == b""
        return outputs

    def test_projects_are_worked_on_and_checked_offline_with_their_locked_packages(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        files = {path: text for one in self.projects().values() for path, text in one.items()}
        checks = {
            language: f'test "$( {use} )" = "$(cat {language}.txt)"'
            for language, use in USE.items()
        }
        files[CONFIG_NAME] = config("python", "node", "rust", checks=checks)
        workspace = self.commit(tmp_path / "repo", files)
        # An agent may start its commands with a login shell. A package that the lockfile does
        # not name is no reason to end a run that does without it.
        task = "\n".join(
            [
                "set -e",
                *(f"{use} > {language}.txt" for language, use in USE.items()),
                f"bash -lc {json.dumps(USE['python'])} > login.txt",
                "if pip install left-pad==1.0 2> hint.txt; then exit 1; fi",
            ]
        )

        outputs, results = self.work(backend, workspace, task)

        assert outputs.summary.status is RunStatus.SUCCEEDED, outputs.summary
        added = [line for line in outputs.patch.decode().splitlines() if line.startswith("+")]
        used = [line for line in added if line in ("+IniConfig", "+7000", "+4711")]
        # In login.txt, node.txt, python.txt and rust.txt.
        assert used == ["+IniConfig", "+7000", "+IniConfig", "+4711"]
        assert any("amp-need-package left-pad 1.0" in line for line in added), added
        # Neither what was installed nor AMP's own files are the agent's work.
        changed = [line for line in outputs.patch.decode().splitlines() if "diff --git" in line]
        assert len(changed) == 5, changed
        assert {result.check.name for result in results} == set(USE)
        assert {result.status for result in results} == {CheckStatus.PASSED}, results

    def test_an_install_script_runs_only_in_the_box_where_its_call_is_denied(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        files = node_project("esbuild", "0.8.57", self.packages.esbuild)
        files[CONFIG_NAME] = config("node")

        outputs = self.rejected(backend, self.commit(tmp_path / "repo", files), "echo > ran.txt")

        # A package that cannot be installed offline is named.
        assert "the package esbuild 0.8.57 could not be installed" in (outputs.summary.error or "")
        events = parse_events(outputs.events)
        denied = {event["destination"] for event in events if event["type"] == "denial"}
        assert "registry.npmjs.org" in denied

    @pytest.mark.parametrize(
        ("language", "named"),
        [("python", "iniconfig 2.3.1"), ("node", "ms 2.1.3"), ("rust", "itoa 1.0.19")],
    )
    def test_a_package_with_another_hash_than_its_lockfile_names_ends_the_run(
        self, backend: SandboxBackend, tmp_path: Path, language: str, named: str
    ) -> None:
        wrong = PackageHashes("0" * 64, "sha512-" + "A" * 86 + "==", "", "0" * 64)
        files = {
            "python": python_project(wrong.iniconfig),
            "node": node_project("ms", "2.1.3", wrong.ms),
            "rust": rust_project(wrong.itoa),
        }[language]
        files[CONFIG_NAME] = config(language)
        workspace = self.commit(tmp_path / "repo", files)

        with pytest.raises(RunRefusedError, match="does not have the hash") as refused:
            self.work(backend, workspace, "echo > ran.txt")

        assert refused.value.status is RunStatus.PACKAGES_REJECTED
        assert named in str(refused.value)
        assert backend.live() == frozenset()

    def test_an_agent_that_needs_another_package_ends_the_run_with_its_reason(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        files = {**self.projects()["python"], CONFIG_NAME: config("python")}
        task = "echo > ran.txt; sh -c \"amp-need-package left-pad 1.3.0 'to align it'; sleep 600\""

        outputs = self.rejected(backend, self.commit(tmp_path / "repo", files), task)

        assert "needs the package left-pad 1.3.0" in (outputs.summary.error or "")
        assert "to align it" in (outputs.summary.error or "")
        assert outputs.summary.duration_ms < 300_000

    @pytest.mark.parametrize(
        ("language", "install"),
        [
            ("python", "pip install left-pad==1.3.0"),
            ("node", "cd web && npm install left-pad@1.3.0"),
            ("rust", "cd native && cargo add left-pad@1.3.0"),
        ],
    )
    def test_a_task_that_fails_for_a_package_it_has_not_names_it(
        self, backend: SandboxBackend, tmp_path: Path, language: str, install: str
    ) -> None:
        files = {**self.projects()[language], CONFIG_NAME: config(language)}

        outputs = self.rejected(backend, self.commit(tmp_path / "repo", files), install)

        assert "needs the package left-pad 1.3.0" in (outputs.summary.error or "")

    def slowly_installed(self, repo: Path, *, at_once: bool) -> Workspace:
        """A project whose installation takes ten minutes: from the start, or once the agent has
        made ``web/slow``."""
        files = node_project("ms", "2.1.3", self.packages.ms)
        # npm runs the project's own scripts too, after it has installed the packages.
        manifest = json.loads(files["web/package.json"])
        manifest["scripts"] = {"postinstall": "test ! -e slow || sleep 600"}
        files["web/package.json"] = json.dumps(manifest)
        files[CONFIG_NAME] = config("node", checks={"test": "true"})
        if at_once:
            files["web/slow"] = "yes\n"
        return self.commit(repo, files)

    @pytest.mark.parametrize("stop", [True, False], ids=["stopped", "at-its-time-limit"])
    def test_a_run_can_end_while_its_packages_are_installed(
        self, backend: SandboxBackend, tmp_path: Path, stop: bool
    ) -> None:
        workspace = self.slowly_installed(tmp_path / "repo", at_once=True)
        request = self.request(workspace, "echo > ran.txt")
        if not stop:
            request = dataclasses.replace(request, time_limit_s=self.begun_after_s)

        with with_packages(backend, request) as with_them, ThreadPoolExecutor() as threads:
            run = threads.submit(execute_run, backend, with_them)
            time.sleep(self.begun_after_s)
            if stop:
                assert not run.done(), run.result()
                request.stopped.set()
            outputs = run.result(timeout=60)

        # How the run ended, and not that a package could not be installed.
        ended = RunStatus.INTERNAL_ERROR if stop else RunStatus.LIMIT_REACHED
        assert outputs.summary.status is ended, outputs.summary
        assert ("stopped" if stop else "limit") in (outputs.summary.error or "")
        assert "microbox stop" not in (outputs.summary.error or ""), "the box was not destroyed"
        assert outputs.patch == b""
        assert parse_events(outputs.events)[0]["type"] == "run_started"
        assert backend.live() == frozenset()

    def test_a_run_can_be_stopped_while_the_packages_of_its_checks_are_installed(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        workspace = self.slowly_installed(tmp_path / "repo", at_once=False)
        request = self.request(workspace, "echo > web/slow")

        with with_packages(backend, request) as with_them, ThreadPoolExecutor() as threads:
            outputs = execute_run(backend, with_them)
            assert outputs.patch, outputs.summary
            box = threads.submit(run_checks, backend, with_them, outputs.patch, outputs.checks)
            time.sleep(self.begun_after_s)
            assert not box.done(), box.result()
            request.stopped.set()
            [result] = box.result(timeout=60)

        assert result.status is CheckStatus.ERROR
        assert "stopped" in (result.error or "")
        assert "microbox stop" not in (result.error or ""), "the box was not destroyed"
        assert backend.live() == frozenset()

    def test_a_run_without_its_packages_never_starts_its_agent(
        self, backend: SandboxBackend, tmp_path: Path
    ) -> None:
        files = {**self.projects()["python"], CONFIG_NAME: config("python")}
        request = self.request(self.commit(tmp_path / "repo", files), "echo > ran.txt")

        try:
            outputs = execute_run(backend, request)
            assert outputs.summary.status is RunStatus.INTERNAL_ERROR, outputs.summary
            error = outputs.summary.error or ""
        except BackendError as refused:
            error = str(refused)

        assert "not fetched" in error
        assert backend.live() == frozenset()
