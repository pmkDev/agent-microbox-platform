"""``amp runs --status`` and ``amp runs --json`` against the sandbox service, which holds runs
of every status of the run interface."""

import dataclasses
import io
import json
import re
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import pytest
from amp_cli.main import main
from amp_sandbox.backend import RunOutputs, RunStatus, SandboxId
from amp_sandbox.fake import FakeBackend
from amp_sandbox.repository_config import CONFIG_NAME
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient

#: The statuses of docs/run-interface.md.
STATUSES = (
    "running",
    "succeeded",
    "internal_error",
    "policy_rejected",
    "limit_reached",
    "patch_rejected",
    "agent_failed",
    "hook_blocked",
    "image_rejected",
    "login_state_found",
    "toolchain_rejected",
    "packages_rejected",
    "stopped",
    "killed",
)

_END_AS = "true # end as "


class EndingBackend(FakeBackend):
    """The fake backend, whose agent run ends with the status that its task names."""

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        task = self._get(sandbox).request.task
        outputs = super().collect(sandbox)
        if not task.startswith(_END_AS):
            return outputs
        status = RunStatus[task.removeprefix(_END_AS).upper()]
        summary = dataclasses.replace(outputs.summary, status=status, error="made to end so")
        return dataclasses.replace(outputs, summary=summary)


@dataclass
class Service:
    client: TestClient
    backend: EndingBackend
    repository: str
    base: str

    def start(self, task: str, **more: str) -> str:
        body = {
            "agent": "scripted",
            "workspace_repository": self.repository,
            "base_commit": self.base,
            "task": task,
            **more,
        }
        response = self.client.post("/v1/runs", json=body)
        assert response.status_code == 202, response.text
        return str(response.json()["run_id"])

    def end(self, run_id: str) -> None:
        deadline = time.monotonic() + 30
        while self.client.get(f"/v1/runs/{run_id}").json()["status"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def start_sleeping(self) -> str:
        run_id = self.start("sleep 60")
        deadline = time.monotonic() + 10
        while not self.backend.live():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        return run_id

    def runs(self) -> list[dict[str, Any]]:
        return self.client.get("/v1/runs").json()


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def service(tmp_path: Path) -> Iterator[Service]:
    """A service without runs. Its repository has one check, which never passes."""
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / CONFIG_NAME).write_text('[checks]\nlint = "false"\n')
    _git(repo, "add", CONFIG_NAME)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    agents = tmp_path / "agents.toml"
    agents.write_text(
        '[agents.scripted]\nimage = "scripted"\nprofiles = []\nsecret_source = "key-proxy"\n'
    )
    backend = EndingBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=90)
    app = create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield Service(client, backend, repo.as_uri(), _git(repo, "rev-parse", "HEAD"))


@pytest.fixture
def every_status(service: Service) -> Iterator[Service]:
    """The service with a run of every status; two succeeded, one of them with a failed check."""
    service.start_sleeping()
    assert service.client.post("/v1/kill").status_code == 200
    assert service.client.post("/v1/kill/release").status_code == 200
    stopped = service.start_sleeping()
    assert service.client.post(f"/v1/runs/{stopped}/stop").status_code == 202
    service.end(stopped)
    service.end(service.start("true", scenario="forbidden-host"))
    for status in RunStatus:
        if status is not RunStatus.SUCCEEDED:
            service.end(service.start(_END_AS + status.label))
    service.end(service.start("echo x > x.txt"))
    running = service.start_sleeping()
    statuses = [run["status"] for run in service.runs()]
    assert sorted(statuses) == sorted([*STATUSES, "succeeded"])
    yield service
    service.client.post(f"/v1/runs/{running}/stop")
    service.end(running)


def amp(service: Service, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    try:
        code = main(list(argv), client=service.client, out=out, err=err)
    except SystemExit as exit_:  # how argparse refuses a command line
        code = int(exit_.code or 0)
    return code, out.getvalue(), err.getvalue()


def test_status_succeeded_lists_only_succeeded_runs_oldest_first(every_status: Service) -> None:
    first, second = [run for run in every_status.runs() if run["status"] == "succeeded"]

    code, out, err = amp(every_status, "runs", "--status", "succeeded")

    assert code == 0, err
    assert out == (
        f"{first['run_id']}  succeeded  forbidden-host  scripted  'true'\n"
        f"{second['run_id']}  succeeded, checks not passed  -  scripted  'echo x > x.txt'\n"
    )


def test_status_filter_works_for_each_status_of_the_run_interface(every_status: Service) -> None:
    _, everything, _ = amp(every_status, "runs")
    runs = every_status.runs()

    for status in STATUSES:
        wanted = {run["run_id"] for run in runs if run["status"] == status}

        code, out, err = amp(every_status, "runs", "--status", status)

        assert code == 0, (status, err)
        lines = [line for line in everything.splitlines(True) if line.split()[0] in wanted]
        assert out == "".join(lines), status


def test_status_without_a_matching_run_lists_nothing(service: Service) -> None:
    service.end(service.start("true"))

    code, out, err = amp(service, "runs", "--status", "agent_failed")

    assert (code, out) == (0, ""), err


@pytest.mark.parametrize("unknown", ["bogus", "succeed", "failed", ""])
@pytest.mark.parametrize("options", [(), ("--json",)], ids=["lines", "json"])
def test_an_unknown_status_is_refused_with_the_valid_ones(
    service: Service,
    capsys: pytest.CaptureFixture[str],
    options: tuple[str, ...],
    unknown: str,
) -> None:
    service.end(service.start("true"))

    code, out, err = amp(service, "runs", *options, "--status", unknown)

    printed = capsys.readouterr()
    said = err + printed.err
    assert code == 2
    assert out + printed.out == ""
    missing = [status for status in STATUSES if not re.search(rf"\b{status}\b", said)]
    assert missing == [], said


def test_json_prints_the_runs_as_the_run_interface_answers_them(
    every_status: Service, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = amp(every_status, "runs", "--json")

    assert code == 0, err
    assert json.loads(out) == every_status.runs()
    assert capsys.readouterr().out == ""


def test_json_keeps_fields_and_statuses_that_amp_does_not_know(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Version 1 of the run interface may add both (docs/run-interface.md).
    runs = [
        {"run_id": "b", "status": "some_later_status", "later_field": {"nested": [1, None]}},
        {"run_id": "a", "status": "succeeded", "task": "two\nlines, \u00fc and \x1b[31m"},
    ]
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, json=runs))
    out, err = io.StringIO(), io.StringIO()

    with httpx2.Client(transport=transport, base_url="http://127.0.0.1") as client:
        try:
            code = main(["runs", "--json"], client=client, out=out, err=err)
        except SystemExit as exit_:
            code = int(exit_.code or 0)

    assert code == 0, err.getvalue() + capsys.readouterr().err
    assert json.loads(out.getvalue()) == runs


def test_json_prints_nothing_that_can_act_on_the_terminal() -> None:
    # A task is text that anyone can write. JSON itself escapes only the controls below U+0020;
    # DEL, the C1 controls and the characters that turn text around must be escaped as well.
    task = "a \x1b[31m b \x7f c \x9b31m d \u202e e \u00fc \U0001f600"
    runs = [{"run_id": "a", "status": "succeeded", "task": task}]
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, json=runs))
    out, err = io.StringIO(), io.StringIO()

    with httpx2.Client(transport=transport, base_url="http://127.0.0.1") as client:
        code = main(["runs", "--json"], client=client, out=out, err=err)

    assert code == 0, err.getvalue()
    printed = out.getvalue().removesuffix("\n")
    assert printed.isascii(), ascii(printed)
    assert printed.isprintable(), ascii(printed)
    assert json.loads(printed) == runs


def test_json_of_no_runs_is_an_empty_array(service: Service) -> None:
    code, out, err = amp(service, "runs", "--json")

    assert code == 0, err
    assert json.loads(out) == []


def test_json_with_status_prints_only_the_matching_runs(every_status: Service) -> None:
    runs = every_status.runs()

    for status in STATUSES:
        code, out, err = amp(every_status, "runs", "--json", "--status", status)

        assert code == 0, (status, err)
        assert json.loads(out) == [run for run in runs if run["status"] == status], status


def test_json_with_status_is_an_empty_array_when_no_run_matches(service: Service) -> None:
    for runs_exist in (False, True):
        if runs_exist:
            service.end(service.start("true"))

        code, out, err = amp(service, "runs", "--status", "killed", "--json")

        assert code == 0, err
        assert json.loads(out) == []


def test_runs_without_new_options_prints_its_lines_as_before(every_status: Service) -> None:
    expected = ""
    for run in every_status.runs():
        status = run["status"]
        if run["task"] == "echo x > x.txt":
            status = "succeeded, checks not passed"
        scenario = run["scenario"] or "-"
        expected += f"{run['run_id']}  {status}  {scenario}  scripted  {run['task']!r}\n"

    assert amp(every_status, "runs") == (0, expected, "")


def test_runs_without_new_options_prints_nothing_when_there_is_no_run(service: Service) -> None:
    assert amp(service, "runs") == (0, "", "")
