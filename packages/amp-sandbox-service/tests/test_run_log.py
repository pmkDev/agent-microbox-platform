"""Following a run: its log through the run interface, live and complete.

The entries come from the real PII service, which a scripted agent talks to as a run's
forwarder does; the run's task itself only waits until the test lets it end.
"""

import json
import re
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from amp_conformance import serve_asgi
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.detection import Finding
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.run_log_store import InMemoryRunLogStore
from amp_pii_service.testing import SANDBOX_SERVICE_TOKEN, static_verifier
from amp_pii_service.testing.run_log import Agent, bash, model, result, text
from amp_sandbox.fake import FakeBackend
from amp_sandbox_service.app import create_app
from amp_sandbox_service.run_log import PiiServiceRunLog
from amp_sandbox_service.storage import FilesystemObjectStore
from starlette.testclient import TestClient

Entry = dict[str, Any]


class _NothingPersonal:
    def detect(self, text: str) -> list[Finding]:
        return []


class Platform:
    """The sandbox service, the PII service next to it, and a run that waits."""

    def __init__(self, client: TestClient, pii: str, body: dict[str, object], gate: Path) -> None:
        self.client, self.pii, self._body, self._gate = client, pii, body, gate

    def start(self) -> str:
        task = f"while [ ! -e {self._gate} ]; do sleep 0.05; done"
        answer = self.client.post("/v1/runs", json={**self._body, "task": task})
        return str(answer.json()["run_id"])

    def end(self, run_id: str) -> dict[str, Any]:
        self._gate.touch()
        return self.ended(run_id)

    def ended(self, run_id: str) -> dict[str, Any]:
        assert wait_until(lambda: self.run(run_id)["status"] != "running")
        return self.run(run_id)

    def run(self, run_id: str) -> dict[str, Any]:
        return self.client.get(f"/v1/runs/{run_id}").json()

    def log(self, run_id: str, start: int | None = None) -> list[Entry]:
        query = "" if start is None else f"?from={start}"
        answer = self.client.get(f"/v1/runs/{run_id}/log{query}")
        assert answer.status_code == 200, answer.text
        assert answer.headers["content-type"].split(";")[0] == "application/jsonl"
        return [json.loads(line) for line in answer.text.split("\n") if line]


def wait_until(condition: Callable[[], bool], seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


Serve = Callable[..., Any]


@pytest.fixture
def platform(agents_file: Path, body: dict[str, object], tmp_path: Path) -> Serve:
    """``platform(*answers)``: with a model that gives ``answers``."""

    @contextmanager
    def serve(
        *answers: list[dict[str, Any]], waiting: InMemoryRunLogStore | None = None
    ) -> Generator[Platform]:
        token = tmp_path / "token"
        token.write_text(SANDBOX_SERVICE_TOKEN)
        with (
            model(*answers) as (upstream, _),
            serve_asgi(
                create_pii_app(
                    upstream_url=upstream,
                    detector=_NothingPersonal(),
                    store=InMemoryMappingStore(ttl_seconds=60),
                    verifier=static_verifier(),
                    run_log=waiting,
                )
            ) as pii,
        ):
            app = create_app(
                agents_file=agents_file,
                backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
                store=FilesystemObjectStore(tmp_path / "store"),
                run_log=PiiServiceRunLog(pii, token),
            )
            with TestClient(app, base_url="http://127.0.0.1") as client:
                yield Platform(client, pii, body, tmp_path / "gate")

    return serve


def said(entries: Sequence[Entry]) -> list[tuple[int, str, str]]:
    return [(e["sequence"], e["type"], str(e.get("text", e.get("tool_call_id")))) for e in entries]


def test_a_run_is_followed_live_and_whoever_joins_late_sees_it_from_the_start(
    platform: Serve,
) -> None:
    script = ([text("I look."), bash("toolu_1", "ls")], [text("Done.")])
    with platform(*script) as p:
        run_id = p.start()
        agent = Agent(p.pii, run=run_id)
        agent.call(text("Fix it."))
        assert wait_until(lambda: len(p.log(run_id)) == 4)
        early = p.log(run_id)
        assert p.run(run_id)["status"] == "running"

        agent.call(result("toolu_1", "README.md"))
        assert wait_until(lambda: len(p.log(run_id, 5)) == 2)
        later = p.log(run_id, 5)
        assert p.run(run_id)["status"] == "running"
        assert p.log(run_id) == [*early, *later]
        assert p.log(run_id, 7) == []

        run = p.end(run_id)
        kept = p.client.get(f"/v1/runs/{run_id}/outputs/log")
        whole = p.log(run_id)

    assert said(whole) == [
        (1, "system_prompt", "You are a coding agent."),
        (2, "user_message", "Fix it."),
        (3, "model_message", "I look."),
        (4, "tool_call", "toolu_1"),
        (5, "tool_result", "README.md"),
        (6, "model_message", "Done."),
    ]
    assert {(e["schema_version"], e["run_id"]) for e in whole} == {(1, run_id)}
    assert run["status"] == "succeeded"
    assert run["outputs"]["log"] is not None
    assert [json.loads(line) for line in kept.text.split("\n") if line] == whole


def test_what_is_said_just_before_a_run_ends_is_in_its_log_when_it_has_ended(
    platform: Serve,
) -> None:
    with platform([text("Done.")]) as p:
        run_id = p.start()
        Agent(p.pii, run=run_id).call(text("Fix it."))
        assert p.end(run_id)["status"] == "succeeded"
        assert said(p.log(run_id))[-1] == (3, "model_message", "Done.")


def test_a_killed_run_keeps_its_log(platform: Serve) -> None:
    with platform([text("Done.")]) as p:
        run_id = p.start()
        Agent(p.pii, run=run_id).call(text("Fix it."))
        p.client.post("/v1/kill")
        run = p.ended(run_id)
        assert run["status"] == "killed"
        assert run["outputs"]["log"] is not None
        assert len(p.log(run_id)) == 3


def test_the_log_says_so_when_entries_were_lost(platform: Serve) -> None:
    waiting = InMemoryRunLogStore()
    with platform([text("One.")], [text("Two.")], waiting=waiting) as p:
        run_id = p.start()
        agent = Agent(p.pii, run=run_id)
        agent.call(text("Fix it."))
        assert wait_until(lambda: len(p.log(run_id)) == 3)
        # As when the PII service's Redis restarts: it knows nothing any more.
        cast(Any, waiting)._runs.clear()
        agent.messages.clear()
        agent.call(text("Go on."))
        p.end(run_id)
        whole = p.log(run_id)

    assert said(whole)[2:4] == [
        (3, "model_message", "One."),
        (4, "gap", "the PII service lost its record of the run: entries can be missing here"),
    ]
    assert whole[3]["source"] == "model_traffic"
    assert said(whole)[-1] == (7, "model_message", "Two.")


def test_every_entry_is_documented_with_its_fields(platform: Serve) -> None:
    """The page's table of entries, against one of each."""
    page = Path(__file__).resolve().parents[3] / "docs" / "run-interface.md"
    rows = re.findall(
        r"^\| `(\w+)` \| ([^|]+) \|", page.read_text().split("### Entries\n")[1], re.M
    )
    documented = {name: set(re.findall(r"`(\w+)`", cell)) for name, cell in rows[:9]}
    waiting = InMemoryRunLogStore()
    script = (
        [{"type": "thinking", "thinking": "Hm."}, text("I look."), bash("toolu_1", "ls")],
        [text("Done.")],
    )
    with platform(*script, waiting=waiting) as p:
        run_id = p.start()
        agent = Agent(p.pii, run=run_id)
        agent.call(text("Fix it."))
        agent.messages += [
            {"role": "assistant", "content": [text("I never said so.")]},
            {"role": "user", "content": [result("toolu_1", "README.md")]},
        ]
        agent.send()
        agent.messages.append({"role": "user", "content": [{"type": "unknown"}]})
        assert agent.send().status_code == 400
        assert wait_until(lambda: len(p.log(run_id)) == 9)
        cast(Any, waiting)._runs.clear()
        p.end(run_id)
        whole = p.log(run_id)

    common = {"schema_version", "run_id", "sequence", "ts", "type"}
    served = {e["type"]: set(e) - common - {"model_call"} for e in whole}
    assert served == documented
    assert all(common <= set(e) for e in whole)
    assert [e["type"] for e in whole if "model_call" not in e] == ["gap"]


def test_the_log_says_so_when_it_could_not_be_collected(
    agents_file: Path, body: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amp_sandbox_service.run_log.DRAIN_S", 0.2)
    token = tmp_path / "token"
    token.write_text("dummy-secret-0000")

    def ended(source: PiiServiceRunLog | None) -> list[Entry]:
        app = create_app(
            agents_file=agents_file,
            backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
            store=FilesystemObjectStore(tmp_path / "store"),
            run_log=source,
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            p = Platform(client, "", body, tmp_path / "gate")
            run_id = p.start()
            assert p.end(run_id)["status"] == "succeeded"
            return p.log(run_id)

    [unreachable] = ended(PiiServiceRunLog("http://127.0.0.1:9", token))
    [without] = ended(None)

    assert unreachable["type"] == without["type"] == "gap"
    assert "could not be read" in unreachable["text"]
    assert "not recorded" in without["text"]
