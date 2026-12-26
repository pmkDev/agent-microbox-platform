"""The run interface as a contract: its version, and its documentation.

``docs/run-interface.md`` is what a caller outside this repository builds on. Its tables are
read here and compared with what the service answers over HTTP, in both directions: what is
documented is asked for, and what the service has must be documented.
"""

import dataclasses
import json
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

import httpx2
import pytest
from amp_sandbox.backend import CheckStatus, RunOutputs, RunStatus, SandboxId
from amp_sandbox.fake import FakeBackend
from amp_sandbox.scenario_workspace import SCENARIO_BASE_COMMIT, build
from amp_sandbox.testing.contract import commit_all
from amp_sandbox.workspace import bundle_start_commit
from amp_sandbox_service.app import (
    OPTIONAL_FIELDS,
    REQUIRED_FIELDS,
    SCENARIOS,
    WORKSPACE_FIELDS,
    create_app,
)
from amp_sandbox_service.interface import HOSTS, ErrorCode
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from starlette.testclient import TestClient
from starlette.types import ASGIApp

DOCUMENT = Path(__file__).resolve().parents[3] / "docs" / "run-interface.md"
JSON = {"Content-Type": "application/json"}
UNKNOWN_RUN = "20261219T000000Z-0000000000000000"
#: A run of an earlier service, whose large outputs were removed.
OLD_RUN = "20250101T000000Z-0000000000000000"
REMOVED_AT = "2025-04-01T00:00:00Z"
UNKNOWN_REPOSITORY = "repo-00000000000000000000000000000000"

Row = dict[str, str]


def table(heading: str) -> list[Row]:
    """The rows of the table under ``heading`` in the documentation, by column name."""
    section = DOCUMENT.read_text(encoding="utf-8").split(f"# {heading}\n", 1)[1]
    lines: list[str] = []
    for line in section.splitlines():
        if line.startswith("|"):
            lines.append(line)
        elif lines or line.startswith("#"):
            break
    header, _, *rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    return [dict(zip(header, row, strict=True)) for row in rows]


def code(cell: str) -> str:
    """The one name in backticks that ``cell`` is."""
    match = re.fullmatch(r"`([^`]+)`", cell)
    assert match, cell
    return match.group(1)


def names(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


OPERATIONS = {code(row["Operation"]): row for row in table("Operations")}
ERRORS = {code(row["Code"]): int(row["HTTP status"]) for row in table("Errors")}
REQUEST_FIELDS = {code(row["Field"]): row for row in table("Starting a run")}
#: What the column Required says of a field of which the request has exactly one.
ONE_OF_TWO = "one of the two"
RUN_FIELDS = {code(row["Field"]) for row in table("A run")}
STATUSES = {code(row["Status"]): row["Exit code"] for row in table("Statuses")}
CHECK_FIELDS = {code(row["Field"]) for row in table("Checks")}
RESULTS = {code(row["Result"]) for row in table("Results")}
OUTPUTS = {code(row["Output"]): code(row["Content type"]) for row in table("Outputs")}


@pytest.fixture
def body(workspace: tuple[str, str]) -> dict[str, object]:
    """A complete ``POST /v1/runs`` body whose task succeeds at once, on a repository that
    names a check."""
    repository = Path(workspace[0].removeprefix("file://"))
    (repository / ".amp.toml").write_text('[checks]\ntests = "echo all well"\n')
    return {
        "agent": "claude-code",
        "workspace_repository": workspace[0],
        "base_commit": commit_all(repository, "with a check"),
        "task": "true",
    }


@pytest.fixture
def store() -> InMemoryObjectStore:
    store = InMemoryObjectStore()
    removal = {"amp_outputs_removed": 1, "removed_at": REMOVED_AT, "outputs": ["log", "patch"]}
    store.put(f"runs/{OLD_RUN}/removed.json", json.dumps(removal).encode())
    return store


@pytest.fixture
def bundle(workspace: tuple[str, str], tmp_path: Path) -> bytes:
    """The workspace's commit, as a caller hands it over."""
    file = tmp_path / "start.bundle"
    bundle_start_commit(tmp_path / "workspace" / ".git" / "objects", workspace[1], file)
    return file.read_bytes()


def announced(client: TestClient, size: int) -> str:
    return str(client.post("/v1/repositories", json={"size_bytes": size}).json()["repository_id"])


def finished(client: TestClient, body: dict[str, object]) -> dict[str, object]:
    run_id = client.post("/v1/runs", json=body).json()["run_id"]
    deadline = time.monotonic() + 30
    while (run := client.get(f"/v1/runs/{run_id}").json())["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return run


# --- The version -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        pytest.param("POST", "/v2/runs", id="start-in-a-later-version"),
        pytest.param("GET", "/v0/runs", id="earlier-version"),
        pytest.param("GET", f"/v2/runs/{UNKNOWN_RUN}", id="read"),
        pytest.param("GET", "/v2/runs/", id="trailing-slash"),
        pytest.param("GET", "/V1/runs", id="capitals"),
        pytest.param("POST", "/runs", id="no-version-start"),
        pytest.param("GET", "/runs", id="no-version-list"),
        pytest.param("POST", "/kill", id="no-version-kill"),
        pytest.param("GET", "/", id="root"),
    ],
)
def test_an_unknown_version_is_refused_with_the_versions_the_service_speaks(
    client: TestClient, body: dict[str, object], method: str, path: str
) -> None:
    response = client.request(method, path, json=body if method == "POST" else None)

    assert response.status_code == 404
    answer = response.json()
    assert answer["code"] == "unknown_version"
    assert answer["versions"] == ["v1"]
    assert "v1" in answer["error"]
    assert client.get("/v1/runs").json() == []


@pytest.mark.parametrize("version", ["v2", "v1.1", "v1beta"])
def test_the_refusal_names_the_version_that_was_asked_for(client: TestClient, version: str) -> None:
    error = client.get(f"/{version}/runs").json()["error"]
    assert error.startswith(f"unknown interface version '{version}'")


# --- Its documentation -------------------------------------------------------------------


def test_every_operation_is_documented_and_every_documented_one_exists(
    client: TestClient,
) -> None:
    [version] = cast(Starlette, client.app).routes
    assert isinstance(version, Mount), "a route outside the version"
    served = {
        f"{method} {version.path}{route.path}"
        for route in version.routes
        if isinstance(route, Route)
        for method in route.methods or ()
        if method != "HEAD"  # Starlette's own, for every GET
    }

    documented = {
        operation.replace("<run id>", "{run_id}")
        .replace("<output>", "{name}")
        .replace("<repository id>", "{repository_id}")
        for operation in OPERATIONS
    }
    assert documented == served


def test_every_operation_answers_as_documented(
    client: TestClient, body: dict[str, object], bundle: bytes
) -> None:
    run_id = str(finished(client, body)["run_id"])
    long = client.post("/v1/runs", json={**body, "task": "sleep 60"}).json()["run_id"]
    bodies: dict[str, object] = {
        "POST /v1/runs": body,
        "POST /v1/repositories": {"size_bytes": len(bundle)},
    }

    for operation, row in OPERATIONS.items():
        method, path = operation.split(" ", 1)
        path = path.replace("<run id>", long if path.endswith("/stop") else run_id)
        path = path.replace("<output>", "events")
        if method == "PUT":
            path = path.replace("<repository id>", announced(client, len(bundle)))
            response = client.put(path, content=bundle)
        else:
            response = client.request(method, path, json=bodies.get(operation))

        assert str(response.status_code) == row["Success"], operation
        if fields := names(row["Answer"]):
            assert set(response.json()) == set(fields), operation


def test_a_run_has_exactly_the_documented_fields(
    client: TestClient, body: dict[str, object]
) -> None:
    run = finished(client, body)

    assert set(run) == RUN_FIELDS
    [listed] = client.get("/v1/runs").json()
    assert listed == run
    [outputs] = [row["Meaning"] for row in table("A run") if row["Field"] == "`outputs`"]
    assert set(cast(dict[str, object], run["outputs"])) == set(names(outputs)) - {"null"}


def test_every_host_name_the_service_answers_to_is_documented() -> None:
    [row] = [row for row in table("Who may call it") if row["Header"] == "`Host`"]
    assert set(names(row["Must be"])) == HOSTS


def test_every_request_field_the_service_accepts_is_documented() -> None:
    accepted = {
        **dict.fromkeys(REQUIRED_FIELDS, "yes"),
        **dict.fromkeys(WORKSPACE_FIELDS, ONE_OF_TWO),
        **dict.fromkeys(OPTIONAL_FIELDS, "no"),
    }
    assert {field: row["Required"] for field, row in REQUEST_FIELDS.items()} == accepted


@pytest.mark.parametrize("field", [field for field in REQUEST_FIELDS if field != "repository_id"])
def test_a_request_field_is_required_as_documented(
    client: TestClient, body: dict[str, object], field: str
) -> None:
    complete = {**body, "scenario": SCENARIOS[0], "time_limit_seconds": 1800}
    assert set(complete) == set(REQUEST_FIELDS) - {"repository_id"}
    del complete[field]

    required = REQUEST_FIELDS[field]["Required"] != "no"
    assert client.post("/v1/runs", json=complete).status_code == (422 if required else 202)


def test_the_documented_scenarios_are_the_catalog_s() -> None:
    assert set(names(REQUEST_FIELDS["scenario"]["Meaning"])) == {*SCENARIOS, "null"}


class EndsAs(FakeBackend):
    """The fake backend, whose runs end with a given agent-microbox status."""

    def __init__(self, status: RunStatus) -> None:
        super().__init__(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
        self.status = status

    def collect(self, sandbox: SandboxId) -> RunOutputs:
        outputs = super().collect(sandbox)
        summary = dataclasses.replace(outputs.summary, status=self.status)
        return dataclasses.replace(outputs, summary=summary)


@pytest.mark.parametrize("status", RunStatus)
def test_every_way_a_run_can_end_is_documented_with_its_exit_code(
    agents_file: Path, body: dict[str, object], status: RunStatus
) -> None:
    app = create_app(agents_file=agents_file, backend=EndsAs(status), store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run = finished(client, body)

    assert STATUSES[str(run["status"])] == str(run["exit_code"])


@pytest.mark.parametrize(
    ("status", "path"), [("stopped", "/v1/runs/{}/stop"), ("killed", "/v1/kill")]
)
def test_a_running_and_an_ended_run_are_documented_with_their_exit_codes(
    client: TestClient, body: dict[str, object], status: str, path: str
) -> None:
    run_id = client.post("/v1/runs", json={**body, "task": "sleep 60"}).json()["run_id"]
    running = client.get(f"/v1/runs/{run_id}").json()
    client.post(path.format(run_id))
    deadline = time.monotonic() + 10
    while (ended := client.get(f"/v1/runs/{run_id}").json())["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)

    assert (running["status"], running["exit_code"]) == ("running", None)
    assert STATUSES["running"] == "`null`"
    assert (ended["status"], str(ended["exit_code"])) == (status, STATUSES[status])
    # Nothing is documented that no run can have.
    assert set(STATUSES) == {"running", "stopped", "killed", *(way.label for way in RunStatus)}


def test_a_run_killed_after_its_outputs_were_collected_keeps_its_patch(
    agents_file: Path, body: dict[str, object]
) -> None:
    class KilledLate(FakeBackend):
        """The kill arrives once the outputs are collected, before they are stored."""

        def collect(self, sandbox: SandboxId) -> RunOutputs:
            outputs = super().collect(sandbox)
            assert client.post("/v1/kill").status_code == 200
            return outputs

    backend = KilledLate(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents_file, backend=backend, store=InMemoryObjectStore())
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run = finished(client, {**body, "task": "echo changed > README.md"})
        patch = client.get(f"/v1/runs/{run['run_id']}/outputs/patch")

    # So a caller goes by the status, as the page says, not by the patch.
    assert run["status"] == "killed"
    assert patch.status_code == 200


def test_a_check_has_exactly_the_documented_fields(
    client: TestClient, body: dict[str, object]
) -> None:
    run = finished(client, {**body, "task": "echo changed > README.md"})

    [check] = cast(list[dict[str, object]], run["checks"])
    assert set(check) == CHECK_FIELDS
    # In the output, each has what the page's text names besides.
    [entry] = client.get(f"/v1/runs/{run['run_id']}/outputs/checks").text.splitlines()
    more = {"schema_version", "run_id", "output", "omitted_bytes"}
    assert set(json.loads(entry)) == CHECK_FIELDS | more
    [content] = [row["Content"] for row in table("Outputs") if row["Output"] == "`checks`"]
    # The last one only once the output is removed (test_retention.py).
    assert more | {"output_removed_at"} <= set(names(content))
    assert {status.value for status in CheckStatus} == RESULTS


def test_every_output_is_served_as_documented(client: TestClient, body: dict[str, object]) -> None:
    run = finished(client, {**body, "task": "echo changed > README.md"})

    assert set(cast(dict[str, object], run["outputs"])) == {*OUTPUTS, "metadata"}
    for output, content_type in OUTPUTS.items():
        response = client.get(f"/v1/runs/{run['run_id']}/outputs/{output}")
        assert response.status_code == 200
        assert response.headers["content-type"].split(";")[0] == content_type
    assert client.get(f"/v1/runs/{run['run_id']}/outputs/metadata").status_code == 404


Provoke = Callable[[TestClient, dict[str, object]], httpx2.Response]


def _start_while_killed(client: TestClient, body: dict[str, object]) -> httpx2.Response:
    client.post("/v1/kill")
    return client.post("/v1/runs", json=body)


def _stop_ended(client: TestClient, body: dict[str, object]) -> httpx2.Response:
    return client.post(f"/v1/runs/{finished(client, body)['run_id']}/stop")


def _output_not_kept(client: TestClient, body: dict[str, object]) -> httpx2.Response:
    run = finished(client, {**body, "task": "exit 3"})
    return client.get(f"/v1/runs/{run['run_id']}/outputs/patch")


#: One request for every error an operation documents, by the operation and the code.
REFUSALS: dict[tuple[str, str], Provoke] = {
    ("POST /v1/runs", "invalid_json"): lambda c, _: c.post(
        "/v1/runs", content=b"agent=x", headers=JSON
    ),
    ("POST /v1/runs", "body_too_large"): lambda c, _: c.post(
        "/v1/runs", content=b" " * (256 * 1024 + 1), headers=JSON
    ),
    ("POST /v1/runs", "invalid_request"): lambda c, body: c.post(
        "/v1/runs", json={**body, "image": "attacker/image"}
    ),
    ("POST /v1/runs", "platform_killed"): _start_while_killed,
    ("POST /v1/runs", "unknown_repository"): lambda c, body: c.post(
        "/v1/runs",
        json={**body, "workspace_repository": None, "repository_id": UNKNOWN_REPOSITORY},
    ),
    ("POST /v1/repositories", "invalid_json"): lambda c, _: c.post(
        "/v1/repositories", content=b"size=1", headers=JSON
    ),
    ("POST /v1/repositories", "body_too_large"): lambda c, _: c.post(
        "/v1/repositories", content=b" " * (256 * 1024 + 1), headers=JSON
    ),
    ("POST /v1/repositories", "invalid_request"): lambda c, _: c.post("/v1/repositories", json={}),
    ("POST /v1/repositories", "repository_too_large"): lambda c, _: c.post(
        "/v1/repositories", json={"size_bytes": 10**12}
    ),
    ("PUT /v1/repositories/<repository id>", "unknown_repository"): lambda c, _: c.put(
        f"/v1/repositories/{UNKNOWN_REPOSITORY}", content=b"x"
    ),
    ("PUT /v1/repositories/<repository id>", "repository_too_large"): lambda c, _: c.put(
        f"/v1/repositories/{announced(c, 1)}", content=b"xx"
    ),
    ("PUT /v1/repositories/<repository id>", "invalid_repository"): lambda c, _: c.put(
        f"/v1/repositories/{announced(c, 1)}", content=b"x"
    ),
    ("GET /v1/runs/<run id>", "unknown_run"): lambda c, _: c.get(f"/v1/runs/{UNKNOWN_RUN}"),
    ("POST /v1/runs/<run id>/stop", "unknown_run"): lambda c, _: c.post(
        f"/v1/runs/{UNKNOWN_RUN}/stop"
    ),
    ("POST /v1/runs/<run id>/stop", "run_ended"): _stop_ended,
    ("GET /v1/runs/<run id>/log", "unknown_run"): lambda c, _: c.get(f"/v1/runs/{UNKNOWN_RUN}/log"),
    ("GET /v1/runs/<run id>/log", "output_removed"): lambda c, _: c.get(f"/v1/runs/{OLD_RUN}/log"),
    ("GET /v1/runs/<run id>/log", "invalid_request"): lambda c, _: c.get(
        f"/v1/runs/{UNKNOWN_RUN}/log?from=0"
    ),
    ("GET /v1/runs/<run id>/outputs/<output>", "unknown_run"): lambda c, _: c.get(
        f"/v1/runs/{UNKNOWN_RUN}/outputs/events"
    ),
    ("GET /v1/runs/<run id>/outputs/<output>", "unknown_output"): _output_not_kept,
    ("GET /v1/runs/<run id>/outputs/<output>", "output_removed"): lambda c, _: c.get(
        f"/v1/runs/{OLD_RUN}/outputs/patch"
    ),
}
#: And for every error that belongs to no operation.
ANY_PATH: dict[str, Provoke] = {
    "from_web_page": lambda c, _: c.get("/v1/runs", headers={"Origin": "http://page.example"}),
    "unknown_host": lambda c, _: c.get("/v1/runs", headers={"Host": "page.example"}),
    "wrong_content_type": lambda c, _: c.post(
        "/v1/runs", content=b"{}", headers={"Content-Type": "text/plain"}
    ),
    "unknown_version": lambda c, _: c.get("/v2/runs"),
    "unknown_operation": lambda c, _: c.get("/v1/runs/"),
    "method_not_allowed": lambda c, _: c.delete("/v1/runs"),
}


def test_every_error_is_documented_with_its_status_and_provoked_here() -> None:
    assert {error.code: error.http_status for error in ErrorCode} == ERRORS
    documented = {
        (operation, error)
        for operation, row in OPERATIONS.items()
        for error in names(row["Errors"])
    }
    assert documented == set(REFUSALS)
    of_an_operation = {error for _, error in REFUSALS}
    assert of_an_operation | set(ANY_PATH) | {"service_error"} == set(ERRORS)


@pytest.mark.parametrize(
    ("error", "provoke"),
    [
        *(pytest.param(error, p, id=f"{op}-{error}") for (op, error), p in REFUSALS.items()),
        *(pytest.param(error, p, id=error) for error, p in ANY_PATH.items()),
    ],
)
def test_every_documented_error_is_answered_with_its_status_and_code(
    client: TestClient, body: dict[str, object], error: str, provoke: Provoke
) -> None:
    response = provoke(client, body)

    assert response.status_code == ERRORS[error]
    answer = response.json()
    assert answer["code"] == error
    assert answer["error"]
    documented: dict[str, dict[str, object]] = {
        "unknown_version": {"versions": ["v1"]},
        "output_removed": {"removed_at": REMOVED_AT},
    }
    more = documented.get(error, {})
    assert {name: answer[name] for name in set(answer) - {"error", "code"}} == more


def test_a_method_a_path_does_not_have_is_told_all_it_has(client: TestClient) -> None:
    methods: dict[str, set[str]] = {}
    for operation in OPERATIONS:
        method, path = operation.split(" ", 1)
        methods.setdefault(path, set()).add(method)
    assert methods["/v1/runs"] == {"GET", "POST"}

    for path, documented in methods.items():
        allowed = client.delete(path).headers["allow"].split(", ")
        assert set(allowed) - {"HEAD"} == documented, path


def test_a_fault_in_the_service_is_answered_without_its_details(
    agents_file: Path, body: dict[str, object]
) -> None:
    class Broken(FakeBackend):
        def live(self) -> frozenset[SandboxId]:
            raise RuntimeError("dummy-planted-credential-0000")

    broken = Broken(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    app = create_app(agents_file=agents_file, backend=broken, store=InMemoryObjectStore())
    # Not as a context manager: the shutdown would fail on the same fault.
    response = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False).post(
        "/v1/kill"
    )

    assert response.status_code == ERRORS["service_error"]
    assert response.json()["code"] == "service_error"
    assert "dummy-planted" not in response.text


@pytest.mark.parametrize(
    ("content", "error"),
    [
        pytest.param(b"[" * 100_000, "invalid_json", id="nested-too-deep"),
        pytest.param(b'{"task": ' + b"9" * 5_000 + b"}", "invalid_json", id="number-too-long"),
        pytest.param(b"\xff", "invalid_json", id="not-utf-8"),
        pytest.param(
            b'{"agent": "claude-code", "workspace_repository": "x", "base_commit": "x",'
            b' "task": "\\ud800"}',
            "invalid_request",
            id="half-a-character",
        ),
    ],
)
def test_a_malformed_body_is_refused_and_is_no_fault_of_the_service(
    client: TestClient, content: bytes, error: str
) -> None:
    response = client.post("/v1/runs", content=content, headers=JSON)

    assert (response.status_code, response.json()["code"]) == (ERRORS[error], error)


def test_the_documented_sizes_are_the_limits(client: TestClient, body: dict[str, object]) -> None:
    text = DOCUMENT.read_text(encoding="utf-8")
    assert "at most 256 KiB" in text
    assert "at most 64 KiB" in text

    task = "#" * (64 * 1024)
    assert client.post("/v1/runs", json={**body, "task": task}).status_code == 202
    assert client.post("/v1/runs", json={**body, "task": f"{task}#"}).status_code == 422
    # The largest body is read (and is no JSON); one byte more is not.
    for size, status in ((256 * 1024, 400), (256 * 1024 + 1, 413)):
        response = client.post("/v1/runs", content=b" " * size, headers=JSON)
        assert response.status_code == status


def test_the_curl_examples_work_as_written(
    tmp_path: Path, backend: FakeBackend, serve: Callable[[ASGIApp], int]
) -> None:
    """Every ``curl`` command of the page, run by a shell as it stands there. Only what this
    test has elsewhere is replaced: the port, and the scenario workspace's directory."""
    text = DOCUMENT.read_text(encoding="utf-8")
    blocks = re.findall(r"^```sh\n(.*?)^```$", text, re.DOTALL | re.MULTILINE)
    examples = [block[block.index("curl ") :] for block in blocks if "curl " in block]
    assert len(examples) == text.count("curl -")
    assert build(tmp_path / "workspace") == SCENARIO_BASE_COMMIT
    agents = tmp_path / "agents.toml"
    agents.write_text(
        '[agents.scripted]\nimage = "scripted"\nprofiles = []\nsecret_source = "key-proxy"\n'
    )
    port = serve(create_app(agents_file=agents, backend=backend, store=InMemoryObjectStore()))

    answers: list[dict[str, object]] = []
    for example in examples:
        command = example.replace("127.0.0.1:8080", f"127.0.0.1:{port}")
        command = command.replace("/opt/amp/scenario-workspace", str(tmp_path / "workspace"))
        done = subprocess.run(  # noqa: S603
            ["/bin/bash", "-c", command], capture_output=True, check=True, timeout=30
        )
        answers.append(json.loads(done.stdout))

    assert [answer for answer in answers if "code" in answer] == []
    [run_id] = [answer["run_id"] for answer in answers if "run_id" in answer]
    with httpx2.Client(base_url=f"http://127.0.0.1:{port}") as client:
        deadline = time.monotonic() + 30
        while (run := client.get(f"/v1/runs/{run_id}").json())["status"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.05)
    assert run["status"] == "succeeded", run
