"""Handing over a repository: what the service takes, and that nothing of it stays.

Through the run interface, with the fake backend; ``handover`` is the hand-over storage the
service was given, looked at from outside.
"""

import asyncio
import socket
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import httpx2
import pytest
from amp_sandbox.backend import BackendError, ExecResult, RunRequest, SandboxId
from amp_sandbox.fake import FakeBackend
from amp_sandbox.testing.contract import git
from amp_sandbox.workspace import bundle_start_commit
from amp_sandbox_service.agents import load_agent_definitions
from amp_sandbox_service.app import create_app
from amp_sandbox_service.interface import ErrorCode, RefusedError
from amp_sandbox_service.repositories import Repositories
from amp_sandbox_service.storage import InMemoryObjectStore
from starlette.testclient import TestClient
from starlette.types import ASGIApp

MIB = 1024 * 1024
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def bundle(workspace: tuple[str, str], tmp_path: Path) -> tuple[bytes, str]:
    _, commit = workspace
    file = tmp_path / "start.bundle"
    bundle_start_commit(tmp_path / "workspace" / ".git" / "objects", commit, file)
    return file.read_bytes(), commit


def hand_over(client: TestClient, content: bytes) -> str:
    announced = client.post("/v1/repositories", json={"size_bytes": len(content)})
    assert announced.status_code == 201, announced.text
    repository_id = str(announced.json()["repository_id"])
    uploaded = client.put(f"/v1/repositories/{repository_id}", content=content)
    assert uploaded.status_code == 200, uploaded.text
    return repository_id


def start(client: TestClient, repository_id: str, commit: str, task: str = "true") -> str:
    accepted = client.post("/v1/runs", json=run_on(repository_id, commit, task))
    assert accepted.status_code == 202, accepted.text
    return str(accepted.json()["run_id"])


def run_on(repository_id: str, commit: str, task: str = "true") -> dict[str, object]:
    return {
        "agent": "claude-code",
        "repository_id": repository_id,
        "base_commit": commit,
        "task": task,
    }


def ended(client: TestClient, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + 30
    while (run := client.get(f"/v1/runs/{run_id}").json())["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return run


def until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_a_run_on_a_handed_over_repository_returns_a_patch(
    client: TestClient, bundle: tuple[bytes, str]
) -> None:
    content, commit = bundle

    run = ended(client, start(client, hand_over(client, content), commit, "echo x > README.md"))

    assert run["status"] == "succeeded", run
    assert (run["workspace_repository"], run["base_commit"]) == (None, commit)
    patch = client.get(f"/v1/runs/{run['run_id']}/outputs/patch").text
    assert "-hello" in patch


def test_an_upload_answers_the_commit_it_holds(
    client: TestClient, bundle: tuple[bytes, str]
) -> None:
    content, commit = bundle
    announced = client.post("/v1/repositories", json={"size_bytes": len(content)}).json()

    answer = client.put(f"/v1/repositories/{announced['repository_id']}", content=content)

    assert answer.json() == {**announced, "base_commit": commit}


# --- Limits -------------------------------------------------------------------------------


def test_a_repository_above_the_limit_is_refused_with_its_size_and_the_limit(
    client: TestClient, handover: Path
) -> None:
    limit = 100 * MIB
    assert client.post("/v1/repositories", json={"size_bytes": limit}).status_code == 201

    refused = client.post("/v1/repositories", json={"size_bytes": limit + MIB})

    assert (refused.status_code, refused.json()["code"]) == (413, "repository_too_large")
    assert "101.0 MiB" in refused.json()["error"]
    assert "100.0 MiB" in refused.json()["error"]
    assert not stored(handover)


def test_an_upload_is_cut_off_where_it_exceeds_what_was_announced(
    client: TestClient, handover: Path
) -> None:
    """Whatever length the upload declares, or none: the bytes are counted as they come."""
    announced = client.post("/v1/repositories", json={"size_bytes": 10}).json()["repository_id"]

    def without_a_length() -> Iterator[bytes]:
        for _ in range(3):
            yield bytes(MIB)

    refused = client.put(f"/v1/repositories/{announced}", content=without_a_length())

    assert (refused.status_code, refused.json()["code"]) == (413, "repository_too_large")
    assert not stored(handover)


def cut_short(bundle: bytes) -> bytes:
    return bundle[:-1]


def of_zeros(bundle: bytes) -> bytes:
    return bytes(len(bundle))


def of_another_ref(bundle: bytes) -> bytes:
    return bundle.replace(b"refs/amp/base", b"refs/heads/ab")


@pytest.mark.parametrize("content", [cut_short, of_zeros, of_another_ref])
def test_an_upload_that_is_no_bundle_of_one_commit_is_refused_and_not_kept(
    client: TestClient,
    handover: Path,
    bundle: tuple[bytes, str],
    content: Callable[[bytes], bytes],
) -> None:
    body = {"size_bytes": len(bundle[0])}
    repository_id = client.post("/v1/repositories", json=body).json()["repository_id"]

    refused = client.put(f"/v1/repositories/{repository_id}", content=content(bundle[0]))

    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_repository")
    assert not stored(handover)
    again = client.put(f"/v1/repositories/{repository_id}", content=bundle[0])
    assert again.json()["code"] == "unknown_repository"


@pytest.mark.parametrize(
    "body", [{}, {"size_bytes": 0}, {"size_bytes": "10"}, {"size_bytes": True}, {"x": 1}, []]
)
def test_a_malformed_announcement_is_refused(client: TestClient, body: object) -> None:
    refused = client.post("/v1/repositories", json=body)

    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")


# --- One repository, one run --------------------------------------------------------------


@pytest.mark.parametrize(
    "repository_id", ["repo-" + "0" * 32, "../runs", "..", "/etc", "repo-1/../x"]
)
def test_a_repository_the_service_does_not_hold_starts_no_run(
    client: TestClient, bundle: tuple[bytes, str], repository_id: str
) -> None:
    refused = client.post("/v1/runs", json=run_on(repository_id, bundle[1]))

    assert (refused.status_code, refused.json()["code"]) == (404, "unknown_repository")
    assert client.get("/v1/runs").json() == []


def test_an_announced_repository_without_its_upload_starts_no_run(
    client: TestClient, bundle: tuple[bytes, str]
) -> None:
    body = {"size_bytes": len(bundle[0])}
    repository_id = client.post("/v1/repositories", json=body).json()["repository_id"]

    refused = client.post("/v1/runs", json=run_on(repository_id, bundle[1]))

    assert refused.json()["code"] == "unknown_repository"


def test_a_second_run_cannot_read_the_first_ones_repository(
    client: TestClient, bundle: tuple[bytes, str]
) -> None:
    content, commit = bundle
    repository_id = hand_over(client, content)
    first = start(client, repository_id, commit, "sleep 60")

    refused = client.post("/v1/runs", json=run_on(repository_id, commit))

    assert refused.json()["code"] == "unknown_repository"
    client.post("/v1/kill")
    ended(client, first)


def test_the_base_commit_is_the_one_that_was_handed_over(
    client: TestClient, bundle: tuple[bytes, str]
) -> None:
    repository_id = hand_over(client, bundle[0])

    refused = client.post("/v1/runs", json=run_on(repository_id, "a" * 40))

    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")
    assert bundle[1] in refused.json()["error"]
    # A refused request leaves the repository for a corrected one.
    assert ended(client, start(client, repository_id, bundle[1]))["status"] == "succeeded"


@pytest.mark.parametrize("fields", [{}, {"repository_id": "r", "workspace_repository": "w"}])
def test_a_run_names_exactly_one_repository(
    client: TestClient, bundle: tuple[bytes, str], fields: dict[str, str]
) -> None:
    body = {"agent": "claude-code", "base_commit": bundle[1], "task": "true", **fields}

    refused = client.post("/v1/runs", json=body)

    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")
    assert "either workspace_repository or repository_id" in refused.json()["error"]


# --- Only by its id, never by where it lies ------------------------------------------------


def by_path(handover: Path, bundle: Path) -> str:
    return str(bundle)


def by_url(handover: Path, bundle: Path) -> str:
    return bundle.as_uri()


def by_encoded_url(handover: Path, bundle: Path) -> str:
    return "file://" + "".join(f"%{byte:02x}" for byte in str(bundle).encode())


def by_detour(handover: Path, bundle: Path) -> str:
    return f"{handover.parent}/x/../{handover.name}/./{bundle.relative_to(handover)}"


def by_link(handover: Path, bundle: Path) -> str:
    link = handover.parent / "link"
    link.symlink_to(handover)
    return str(link / bundle.relative_to(handover))


def by_the_processs_root(handover: Path, bundle: Path) -> str:
    return f"/proc/self/root{bundle}"


def by_a_name_git_completes(handover: Path, bundle: Path) -> str:
    return str(bundle.with_suffix(""))


def the_storage_itself(handover: Path, bundle: Path) -> str:
    return str(handover)


def relative(handover: Path, bundle: Path) -> str:
    return f"../../../../../../../../../..{bundle}"


SPELLINGS = [
    by_path,
    by_url,
    by_encoded_url,
    by_detour,
    by_link,
    by_the_processs_root,
    by_a_name_git_completes,
    the_storage_itself,
    relative,
]


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_run_cannot_name_a_repository_by_its_place_in_the_storage(
    client: TestClient,
    handover: Path,
    bundle: tuple[bytes, str],
    spelling: Callable[[Path, Path], str],
) -> None:
    """Else a caller could give the service's own git what was not checked yet, or what
    another caller handed over."""
    lies_at = handover / hand_over(client, bundle[0]) / "workspace.bundle"
    assert lies_at.exists()
    body = run_on("", bundle[1]) | {
        "repository_id": None,
        "workspace_repository": spelling(handover, lies_at),
    }

    refused = client.post("/v1/runs", json=body)

    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")
    assert client.get("/v1/runs").json() == []


def test_a_half_uploaded_repository_starts_no_run(
    agents_file: Path,
    backend: FakeBackend,
    handover: Path,
    workspace: tuple[str, str],
    tmp_path: Path,
    serve: Callable[[ASGIApp], int],
) -> None:
    """One byte short, the whole bundle is on disk and nothing of it was checked: this one
    holds a branch, which git would clone."""
    file = tmp_path / "branch.bundle"
    git(tmp_path / "workspace", "bundle", "create", "--quiet", str(file), "main")
    content = file.read_bytes()
    app = create_app(
        agents_file=agents_file, backend=backend, store=InMemoryObjectStore(), handover=handover
    )
    port = serve(app)
    base = f"http://127.0.0.1:{port}/v1"
    announced = httpx2.post(f"{base}/repositories", json={"size_bytes": len(content) + 1})
    repository_id = announced.json()["repository_id"]
    lies_at = handover / repository_id / "workspace.bundle"

    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(
            f"PUT /v1/repositories/{repository_id} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Content-Length: {len(content) + 1}\r\n\r\n".encode()
            + content
        )
        until(lambda: lies_at.exists())
        by_id = run_on(repository_id, workspace[1])
        by_place = by_id | {"repository_id": None, "workspace_repository": str(lies_at)}

        refused = [httpx2.post(f"{base}/runs", json=body) for body in (by_id, by_place)]

    codes = [(answer.status_code, answer.json().get("code")) for answer in refused]
    assert codes == [(404, "unknown_repository"), (422, "invalid_request")]


# --- It is removed, however its run ends --------------------------------------------------


def stored(handover: Path) -> list[Path]:
    return sorted(handover.rglob("*"))


@pytest.fixture
def held(client: TestClient, handover: Path, bundle: tuple[bytes, str]) -> str:
    repository_id = hand_over(client, bundle[0])
    assert [path.name for path in stored(handover)] == [repository_id, "workspace.bundle"]
    return repository_id


@pytest.mark.parametrize(("task", "status"), [("true", "succeeded"), ("exit 3", "agent_failed")])
def test_a_repository_is_gone_when_its_run_has_ended(
    client: TestClient, handover: Path, bundle: tuple[bytes, str], held: str, task: str, status: str
) -> None:
    run = ended(client, start(client, held, bundle[1], task))

    assert run["status"] == status
    assert not stored(handover)


def test_a_repository_is_gone_after_a_kill(
    client: TestClient, backend: FakeBackend, handover: Path, bundle: tuple[bytes, str], held: str
) -> None:
    run_id = start(client, held, bundle[1], "sleep 60")
    until(backend.live)

    client.post("/v1/kill")

    assert ended(client, run_id)["status"] == "killed"
    assert not stored(handover)


def test_the_repository_of_a_run_that_was_killed_while_it_waited_is_gone(
    client: TestClient, backend: FakeBackend, handover: Path, bundle: tuple[bytes, str]
) -> None:
    # One more than the service runs at once.
    *_, run_id = [
        start(client, hand_over(client, bundle[0]), bundle[1], "sleep 60") for _ in range(3)
    ]
    until(lambda: len(backend.live()) == 2)

    client.post("/v1/kill")

    assert ended(client, run_id)["status"] == "killed"
    until(lambda: not stored(handover))


def serve(agents_file: Path, backend: FakeBackend, handover: Path) -> TestClient:
    app = create_app(
        agents_file=agents_file, backend=backend, store=InMemoryObjectStore(), handover=handover
    )
    return TestClient(app, base_url="http://127.0.0.1")


def test_a_repository_is_gone_after_the_time_limit(
    agents_file: Path, handover: Path, bundle: tuple[bytes, str]
) -> None:
    backend = FakeBackend(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=0.5)
    with serve(agents_file, backend, handover) as client:
        run = ended(client, start(client, hand_over(client, bundle[0]), bundle[1], "sleep 60"))

        assert run["status"] == "limit_reached"
        assert not stored(handover)


class Failing(FakeBackend):
    def start(self, request: RunRequest) -> SandboxId:
        raise RuntimeError("the backend has a fault")


def test_a_repository_is_gone_after_a_fault_in_the_backend(
    agents_file: Path, handover: Path, bundle: tuple[bytes, str]
) -> None:
    backend = Failing(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    with serve(agents_file, backend, handover) as client:
        run = ended(client, start(client, hand_over(client, bundle[0]), bundle[1]))

        assert run["status"] == "internal_error"
        assert not stored(handover)


def test_a_stopped_service_leaves_no_repository(
    agents_file: Path, backend: FakeBackend, handover: Path, bundle: tuple[bytes, str]
) -> None:
    with serve(agents_file, backend, handover) as client:
        start(client, hand_over(client, bundle[0]), bundle[1], "sleep 60")
        hand_over(client, bundle[0])  # and one that waits for its run

    assert not stored(handover)


class Crashed(FakeBackend):
    """What a service that died left behind: a sandbox nobody waits for."""

    def exec(self, sandbox: SandboxId) -> ExecResult:
        raise AssertionError("no run uses this sandbox")


def test_a_service_that_starts_after_a_crash_clears_what_the_last_one_left(
    agents_file: Path, handover: Path, workspace: tuple[str, str]
) -> None:
    backend = Crashed(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    left = RunRequest(
        run_id="left",
        agent=load_agent_definitions(agents_file)["claude-code"],
        workspace_repository=workspace[0],
        base_commit=workspace[1],
        task="true",
    )
    backend.start(left)
    (handover / "repo-left").mkdir()
    (handover / "repo-left" / "workspace.bundle").write_bytes(b"left")
    # This is for the next runs, whatever happened to the last ones.
    (handover / "package-cache").mkdir()
    (handover / "package-cache" / "package").write_bytes(b"cached")

    with serve(agents_file, backend, handover) as client:
        assert client.get("/v1/runs").json() == []
        assert backend.live() == frozenset()
        assert not (handover / "repo-left").exists()
    assert (handover / "package-cache" / "package").read_bytes() == b"cached"


def test_a_backend_that_answers_a_little_later_is_asked_again(
    agents_file: Path, handover: Path, workspace: tuple[str, str]
) -> None:
    """Else what a crashed service left would stay until the next kill."""

    class Late(FakeBackend):
        refused = 0

        def live(self) -> frozenset[SandboxId]:
            if self.refused < 2:
                self.refused += 1
                raise ConnectionError("not there yet")
            return super().live()

    backend = Late(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    agent = load_agent_definitions(agents_file)["claude-code"]
    backend.start(RunRequest("left", agent, workspace[0], workspace[1], "true"))

    with serve(agents_file, backend, handover):
        assert backend.live() == frozenset()


def test_a_backend_that_cannot_be_asked_does_not_stop_the_service(
    agents_file: Path, handover: Path
) -> None:
    class Away(FakeBackend):
        away = True

        def live(self) -> frozenset[SandboxId]:
            if self.away:
                raise ConnectionError("not there yet")
            return super().live()

    (handover / "repo-left").mkdir()
    backend = Away(model_credential="dummy-planted-credential-0000", wall_clock_limit_s=30)
    with serve(agents_file, backend, handover) as client:
        assert client.get("/v1/runs").status_code == 200
        assert not stored(handover)
        backend.away = False  # the service stops through it


def test_one_sandbox_that_cannot_be_destroyed_does_not_keep_the_others(
    agents_file: Path, handover: Path
) -> None:
    class Leftovers(FakeBackend):
        def __init__(self) -> None:
            super().__init__(model_credential="dummy-secret-0000", wall_clock_limit_s=30)
            self.left = {SandboxId("a"), SandboxId("b"), SandboxId("c")}
            self.stuck = True

        def live(self) -> frozenset[SandboxId]:
            return frozenset(self.left)

        def destroy(self, sandbox: SandboxId) -> None:
            if self.stuck:
                self.stuck = False
                raise BackendError("the API server did not answer")
            self.left.discard(sandbox)

    backend = Leftovers()
    with serve(agents_file, backend, handover):
        assert len(backend.left) == 1


def test_a_repository_no_run_asks_for_is_gone_after_a_while(
    agents_file: Path, backend: FakeBackend, handover: Path, bundle: tuple[bytes, str]
) -> None:
    app = create_app(
        agents_file=agents_file,
        backend=backend,
        store=InMemoryObjectStore(),
        handover=handover,
        repository_ttl_s=0.5,
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        used = start(client, hand_over(client, bundle[0]), bundle[1], "sleep 2")
        unused = hand_over(client, bundle[0])

        until(lambda: not (handover / unused).exists())

        assert client.post("/v1/runs", json=run_on(unused, bundle[1])).status_code == 404
        # A repository whose run has started is that run's, however long it takes.
        assert ended(client, used)["status"] == "succeeded"


def test_an_upload_that_stalls_ends_with_its_time(
    agents_file: Path, backend: FakeBackend, handover: Path, serve: Callable[[ASGIApp], int]
) -> None:
    """Else it would keep its file open, and the disk space taken, for as long as the
    caller holds the connection."""
    port = serve(
        create_app(
            agents_file=agents_file,
            backend=backend,
            store=InMemoryObjectStore(),
            handover=handover,
            repository_ttl_s=0.5,
        )
    )
    base = f"http://127.0.0.1:{port}/v1/repositories"
    announced = httpx2.post(base, json={"size_bytes": 10}).json()["repository_id"]

    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(
            f"PUT /v1/repositories/{announced} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Content-Length: 10\r\n\r\nx".encode()
        )
        answer = connection.recv(64 * 1024)

    assert answer.startswith(b"HTTP/1.1 404"), answer
    assert not stored(handover)


def test_an_upload_that_outlasts_its_time_is_refused_and_not_kept(tmp_path: Path) -> None:
    repositories = Repositories(tmp_path, MIB)
    repository_id = repositories.announce(2)

    async def slow() -> AsyncIterator[bytes]:
        yield b"x"
        repositories.expire(repository_id)
        yield b"x"

    with pytest.raises(RefusedError) as refused:
        asyncio.run(repositories.receive(repository_id, slow()))

    assert refused.value.reason is ErrorCode.UNKNOWN_REPOSITORY
    assert not stored(tmp_path)
