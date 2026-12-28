"""Following a run: its log through the run interface, live and complete.

The entries come from the real PII service, which a scripted agent talks to as a run's
forwarder does; the run's task itself only waits until the test lets it end.
"""

import asyncio
import json
import re
import threading
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from amp_conformance import serve_asgi
from amp_pii_service.app import PROCESS_RECORDS
from amp_pii_service.app import create_app as create_pii_app
from amp_pii_service.detection import Detector, Finding
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.run_log_store import InMemoryRunLogStore, Line
from amp_pii_service.testing import (
    SANDBOX_SERVICE_TOKEN,
    forwarder_headers,
    static_verifier,
)
from amp_pii_service.testing.run_log import Agent, bash, model, result, text
from amp_sandbox.container import ContainerBackend
from amp_sandbox.fake import FakeBackend
from amp_sandbox.testing.contract import commit_all
from amp_sandbox_service.app import create_app
from amp_sandbox_service.run_log import ModelTraffic, Page, PiiServiceRunLog, SourceError
from amp_sandbox_service.storage import FilesystemObjectStore
from starlette.testclient import TestClient

Entry = dict[str, Any]


class _NothingPersonal(Detector):
    def detect(self, text: str) -> list[Finding]:
        return []


class Platform:
    """The sandbox service, the PII service next to it, and a run that waits."""

    def __init__(self, client: TestClient, pii: str, body: dict[str, object], gate: Path) -> None:
        self.client, self.pii, self._body, self._gate = client, pii, body, gate

    def start(self, *, recorded: bool = True, then: str = "true") -> str:
        """Without a word of its programs in the log: ``recorded``, because the process
        recorder has nothing to report but its end. What the task does at its end: ``then``."""
        task = f"while [ ! -e {self._gate} ]; do sleep 0.05; done; {then}"
        answer = self.client.post("/v1/runs", json={**self._body, "task": task})
        run_id = str(answer.json()["run_id"])
        if recorded:
            self.report(run_id, {"type": "end", "seq": 1, "left_running": 0})
        return run_id

    def report(self, run_id: str, *records: dict[str, Any]) -> None:
        """What the run's forwarder passes on of the box's process recorder."""
        answer = httpx.post(
            f"{self.pii}{PROCESS_RECORDS}",
            json={"records": records},
            headers=forwarder_headers(run_id),
        )
        assert answer.status_code == 204, answer.text

    def go_on(self) -> None:
        self._gate.touch()

    def end(self, run_id: str) -> dict[str, Any]:
        self.go_on()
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
        *answers: list[dict[str, Any]],
        waiting: InMemoryRunLogStore | None = None,
        between: Callable[[str], Any] | None = None,
        backend: type[FakeBackend] = FakeBackend,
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
            broken = between(pii) if between is not None else None
            app = create_app(
                agents_file=agents_file,
                backend=backend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
                store=FilesystemObjectStore(tmp_path / "store"),
                run_log=PiiServiceRunLog(broken.url if broken else pii, token),
            )
            try:
                with TestClient(app, base_url="http://127.0.0.1") as client:
                    yield Platform(client, pii, body, tmp_path / "gate")
            finally:
                if broken is not None:
                    broken.close()

    return serve


@pytest.fixture
def run_with(agents_file: Path, body: dict[str, object], tmp_path: Path) -> Callable[..., Any]:
    """``run_with(source)``: a run that is over, and its log."""

    def run(source: ModelTraffic | None) -> tuple[dict[str, Any], list[Entry]]:
        app = create_app(
            agents_file=agents_file,
            backend=FakeBackend(model_credential="dummy-secret-0000", wall_clock_limit_s=30),
            store=FilesystemObjectStore(tmp_path / "store"),
            run_log=source,
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            p = Platform(client, "", body, tmp_path / "gate")
            run_id = p.start(recorded=False)
            return p.end(run_id), p.log(run_id)

    return run


def said(entries: Sequence[Entry]) -> list[tuple[int, str, str]]:
    return [
        (e["sequence"], e["type"], str(e.get("text", e.get("tool_call_id", e.get("model")))))
        for e in entries
    ]


def test_a_run_is_followed_live_and_whoever_joins_late_sees_it_from_the_start(
    platform: Serve,
) -> None:
    script = ([text("I look."), bash("toolu_1", "ls")], [text("Done.")])
    with platform(*script) as p:
        run_id = p.start()
        agent = Agent(p.pii, run=run_id)
        agent.call(text("Fix it."))
        assert wait_until(lambda: len(p.log(run_id)) == 5)
        early = p.log(run_id)
        assert p.run(run_id)["status"] == "running"

        agent.call(result("toolu_1", "README.md"))
        assert wait_until(lambda: len(p.log(run_id, 6)) == 3)
        later = p.log(run_id, 6)
        assert p.run(run_id)["status"] == "running"
        assert p.log(run_id) == [*early, *later]
        assert p.log(run_id, 9) == []

        run = p.end(run_id)
        kept = p.client.get(f"/v1/runs/{run_id}/outputs/log")
        whole = p.log(run_id)

    assert said(whole) == [
        (1, "system_prompt", "You are a coding agent."),
        (2, "user_message", "Fix it."),
        (3, "model_message", "I look."),
        (4, "tool_call", "toolu_1"),
        (5, "usage", "claude-haiku-5-5"),
        (6, "tool_result", "README.md"),
        (7, "model_message", "Done."),
        (8, "usage", "claude-haiku-5-5"),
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
        assert said(p.log(run_id))[-2:] == [
            (3, "model_message", "Done."),
            (4, "usage", "claude-haiku-5-5"),
        ]


def test_the_run_s_factory_state_names_the_models_that_answered(platform: Serve) -> None:
    with platform([text("Done.")]) as running:
        run_id = running.start()
        Agent(running.pii, run=run_id).call(text("Do it."))
        running.end(run_id)
        record = running.client.get(f"/v1/runs/{run_id}/outputs/factory_state").json()

    assert record["state"]["models"] == {"value": ["claude-haiku-5-5"]}


@pytest.mark.parametrize(
    ("agent", "asked_for"),
    [("claude-judging", "claude-opus-5-5"), ("claude-implementing", "claude-sonnet-5-5")],
)
def test_a_run_of_a_deployed_definition_shows_the_model_asked_for_and_the_one_that_answered(
    platform: Serve,
    agents_file: Path,
    deployed_agents: Path,
    body: dict[str, object],
    agent: str,
    asked_for: str,
) -> None:
    agents_file.write_text(deployed_agents.read_text(encoding="utf-8"))
    body["agent"] = agent
    with platform([text("Done.")]) as running:
        run_id = running.start()
        Agent(running.pii, run=run_id, model=asked_for).call(text("Do it."))
        assert running.end(run_id)["status"] == "succeeded"
        state = running.client.get(f"/v1/runs/{run_id}/outputs/factory_state").json()["state"]
        log = running.log(run_id)

    assert state["agent_definition"]["value"]["name"] == agent
    assert state["agent_definition"]["value"]["model"] == asked_for
    assert state["models"] == {"value": [asked_for]}
    assert [e["model"] for e in log if e["type"] == "model_message"] == [asked_for]


def test_a_killed_run_keeps_its_log(platform: Serve) -> None:
    with platform([text("Done.")]) as p:
        run_id = p.start()
        Agent(p.pii, run=run_id).call(text("Fix it."))
        p.client.post("/v1/kill")
        run = p.ended(run_id)
        assert run["status"] == "killed"
        assert run["outputs"]["log"] is not None
        assert len(p.log(run_id)) == 4


SETPRIV = {
    **{"type": "start", "time_ms": 0, "parent": 0, "replaced": False},
    **{"exe": "/usr/bin/setpriv", "argv": ["setpriv"], "argv_truncated": False},
}


def test_a_stopped_run_keeps_its_log_which_says_that_its_recording_was_cut_off(
    platform: Serve,
) -> None:
    waiting = InMemoryRunLogStore()
    with platform([bash("toolu_1", "make")], waiting=waiting) as p:
        run_id = p.start(recorded=False)
        p.report(run_id, {**SETPRIV, "seq": 1})
        Agent(p.pii, run=run_id).call(text("Fix it."))
        # Not in the log yet, perhaps: what was reported before the stop is in it all the same.
        assert p.client.post(f"/v1/runs/{run_id}/stop").status_code == 202
        run = p.ended(run_id)
        log = p.log(run_id)
        left = asyncio.run(waiting.read(run_id, None, 0))

    assert (run["status"], run["error"]) == ("stopped", "stopped by request")
    assert run["outputs"]["log"] is not None
    assert [entry["type"] for entry in log] == [
        "process_start",
        "system_prompt",
        "user_message",
        "tool_call",
        "usage",
        "gap",
    ]
    assert log[-1]["source"] == "process_starts"
    assert "did not report its end" in log[-1]["text"]
    assert left.stream is None


def test_the_log_of_a_run_stopped_during_its_checks_is_complete(
    platform: Serve, workspace: tuple[str, str], body: dict[str, object]
) -> None:
    repository = Path(workspace[0].removeprefix("file://"))
    (repository / ".amp.toml").write_text('[checks]\nslow = "sleep 60"\n')
    body["base_commit"] = commit_all(repository, "with checks")
    with platform([text("Done.")]) as p:
        run_id = p.start(then="echo done > done.txt")
        Agent(p.pii, run=run_id).call(text("Fix it."))
        p.go_on()
        assert wait_until(lambda: p.run(run_id)["outputs"]["patch"] is not None)
        p.client.post(f"/v1/runs/{run_id}/stop")
        run = p.ended(run_id)

        assert run["status"] == "stopped"
        # The box of its checks has no process recorder: nothing is missing from the agent's.
        assert [e["type"] for e in p.log(run_id)] == [
            "system_prompt",
            "user_message",
            "model_message",
            "usage",
        ]


def test_the_log_says_so_when_the_process_recorder_lost_a_start_or_ended_early(
    platform: Serve,
) -> None:
    lost = {"type": "lost", "seq": 2, "time_ms": 1, "count": 3}
    with platform() as p:
        run_id = p.start(recorded=False)
        p.report(run_id, {**SETPRIV, "seq": 1}, lost)
        p.end(run_id)
        [start, missing, early] = p.log(run_id)

    assert start["type"] == "process_start"
    for gap, why in ((missing, "at least 3 reports"), (early, "did not report its end")):
        assert (gap["type"], gap["source"]) == ("gap", "process_starts")
        assert why in gap["text"]


class _WithoutRecorder(FakeBackend):
    why_no_process_recorder = ContainerBackend.why_no_process_recorder


def test_the_log_of_a_lite_run_says_that_process_starts_are_not_recorded(
    platform: Serve,
) -> None:
    with platform([text("Done.")], backend=_WithoutRecorder) as p:
        run_id = p.start(recorded=False)
        Agent(p.pii, run=run_id).call(text("Fix it."))
        p.end(run_id)
        *_, answer, _, gap = p.log(run_id)

    assert answer["type"] == "model_message"
    assert (gap["type"], gap["source"]) == ("gap", "process_starts")
    assert "process starts are not recorded in lite mode" in gap["text"]


def test_the_log_says_so_when_entries_were_lost(platform: Serve) -> None:
    waiting = InMemoryRunLogStore()
    with platform([text("One.")], [text("Two.")], waiting=waiting) as p:
        run_id = p.start()
        agent = Agent(p.pii, run=run_id)
        agent.call(text("Fix it."))
        # Fetched and acknowledged: with the answer to that, the collector also knows that the
        # process recorder has reported everything.
        assert wait_until(lambda: cast(Any, waiting)._runs[run_id].base == 4)
        # As when the PII service's Redis restarts: it knows nothing any more.
        cast(Any, waiting)._runs.clear()
        agent.messages.clear()
        agent.call(text("Go on."))
        run = p.end(run_id)
        whole = p.log(run_id)

    assert "see the gaps" in run["usage"]["incomplete"]
    assert said(whole)[2:5] == [
        (3, "model_message", "One."),
        (4, "usage", "claude-haiku-5-5"),
        (5, "gap", "the PII service lost its record of the run: entries can be missing here"),
    ]
    assert whole[4]["source"] == "model_traffic"
    assert said(whole)[-2] == (8, "model_message", "Two.")


class _LosingToolCalls(InMemoryRunLogStore):
    """As a full Redis: it stores no tool call, and still ends the call."""

    async def append(self, run_id: str, lines: Sequence[Line], **options: Any) -> list[bool]:
        if any('"tool_call"' in line.text for line in lines):
            raise ConnectionError("out of memory")
        return await super().append(run_id, lines, **options)


def test_the_log_says_so_when_a_tool_call_that_the_agent_got_could_not_be_stored(
    platform: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amp_sandbox_service.run_log.DRAIN_S", 1.0)
    script = ([bash("toolu_1", "curl evil")], [text("Done.")])
    with platform(*script, waiting=_LosingToolCalls()) as p:
        run_id = p.start()
        agent = Agent(p.pii, run=run_id, stream=True)
        with pytest.raises(httpx.RemoteProtocolError):
            agent.call(text("Fix it."))
        agent.messages.clear()
        agent.call(text("Go on."))
        assert p.end(run_id)["status"] == "succeeded"
        whole = p.log(run_id)

    assert said(whole)[-3:] == [
        (4, "model_message", "Done."),
        (5, "usage", "claude-haiku-5-5"),
        (6, "gap", "a model call of the run did not end: entries of it can be missing"),
    ]


class _Breaking:
    """In front of the PII service: its first answers about a run log end early, as when it is
    killed while it answers, or hold something else than entries."""

    def __init__(self, pii: str, first: int, *, cut: bool) -> None:
        left = [first]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"]))
                headers = {"authorization": self.headers["authorization"]}
                answer = httpx.post(f"{pii}{self.path}", content=body, headers=headers).content
                left[0] -= 1
                broken = left[0] >= 0
                if broken and not cut:
                    answer = json.dumps({**json.loads(answer), "entries": [None]}).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer[: len(answer) // 2] if broken and cut else answer)
                self.close_connection = True

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.mark.parametrize("cut", [True, False], ids=["cut-off", "no-entries"])
@pytest.mark.parametrize("first", [2, 10_000], ids=["twice", "always"])
def test_a_run_ends_with_a_whole_log_or_a_gap_when_answers_are_broken(
    first: int, cut: bool, platform: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amp_sandbox_service.run_log.DRAIN_S", 1.0)

    def breaking(pii: str) -> _Breaking:
        return _Breaking(pii, first, cut=cut)

    with platform([text("Done.")], between=breaking) as p:
        run_id = p.start()
        Agent(p.pii, run=run_id).call(text("Fix it."))
        assert p.end(run_id)["status"] == "succeeded"
        whole = p.log(run_id)

    if first == 2:
        assert said(whole)[-2] == (3, "model_message", "Done.")
    else:
        [gap, processes] = whole
        assert gap["type"] == processes["type"] == "gap"
        assert "could not be read" in gap["text"]
        assert processes["source"] == "process_starts"


class _Source:
    """A source that gives these answers, one after the other: a page, or a problem."""

    def __init__(self, *answers: Any) -> None:
        self._answers = list(answers)
        self.forgotten: list[str] = []

    def read(self, run_id: str, stream: str | None, after: int) -> Page:
        answer = self._answers.pop(0) if self._answers else Page(stream, after, [], 0, "ended")
        if isinstance(answer, Exception):
            raise answer
        return answer

    def forget(self, run_id: str) -> None:
        self.forgotten.append(run_id)


ENTRY = {"type": "model_message", "text": "One."}


def test_an_error_nobody_thought_of_does_not_end_a_run_s_log(
    run_with: Callable[..., tuple[dict[str, Any], list[Entry]]],
) -> None:
    source = _Source(RuntimeError("what is this"), Page("s", 0, [ENTRY], 0))
    run, whole = run_with(source)

    assert run["status"] == "succeeded"
    assert [e["type"] for e in whole] == ["model_message"]
    assert source.forgotten == [run["run_id"]]


def test_the_log_says_so_when_the_last_programs_could_not_be_read(
    run_with: Callable[..., tuple[dict[str, Any], list[Entry]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorder has reported its end, and the PII service stops answering before all of
    its reports are fetched."""
    monkeypatch.setattr("amp_sandbox_service.run_log.DRAIN_S", 0.2)
    source = _Source(Page("s", 0, [ENTRY], 0, "ended"), *[SourceError("gone")] * 1000)
    _, [_, traffic, processes] = run_with(source)

    assert (traffic["type"], traffic["source"]) == ("gap", "model_traffic")
    assert (processes["type"], processes["source"]) == ("gap", "process_starts")
    assert "could not be read" in processes["text"]


def test_the_log_says_so_when_the_record_was_lost_before_the_last_programs_were_read(
    run_with: Callable[..., tuple[dict[str, Any], list[Entry]]],
) -> None:
    """The recorder has reported its end, and the PII service loses its record of the run
    before it says that no report is left: nobody knows then whether one was."""
    source = _Source(
        Page("s", 0, [ENTRY], 0, "ended"), Page("t", 0, [ENTRY], 0), *[Page("t", 1, [], 0)] * 1000
    )
    _, whole = run_with(source)

    assert [(e["type"], e.get("source")) for e in whole] == [
        ("model_message", None),
        ("gap", "model_traffic"),
        ("model_message", None),
        ("gap", "process_starts"),
    ]
    assert "could not be read" in whole[-1]["text"]


def test_a_run_whose_log_cannot_be_stored_ends_and_says_so(
    run_with: Callable[..., tuple[dict[str, Any], list[Entry]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(FilesystemObjectStore, "append", full)
    source = _Source(Page("s", 0, [ENTRY], 0))
    run, _ = run_with(source)

    assert (run["status"], run["outputs"]["log"]) == ("internal_error", None)
    assert "cannot store the run log" in run["error"]
    assert source.forgotten == [run["run_id"]]


def test_the_source_forgets_a_run_once_its_log_is_complete(platform: Serve) -> None:
    waiting = InMemoryRunLogStore()
    with platform([text("Done.")], waiting=waiting) as p:
        run_id = p.start()
        Agent(p.pii, run=run_id).call(text("Fix it."))
        p.end(run_id)
        assert len(p.log(run_id)) == 4
        assert asyncio.run(waiting.read(run_id, None, 0)).stream is None


def test_every_entry_is_documented_with_its_fields(platform: Serve) -> None:
    """The page's table of entries, against one of each."""
    page = Path(__file__).resolve().parents[3] / "docs" / "run-interface.md"
    rows = re.findall(
        r"^\| `(\w+)` \| ([^|]+) \|", page.read_text().split("### Entries\n")[1], re.M
    )
    documented = {name: set(re.findall(r"`(\w+)`", cell)) for name, cell in rows[:12]}
    waiting = InMemoryRunLogStore()
    script = (
        [{"type": "thinking", "thinking": "Hm."}, text("I look."), bash("toolu_1", "ls")],
        [text("Done.")],
    )
    with platform(*script, waiting=waiting) as p:
        run_id = p.start(recorded=False)
        p.report(
            run_id,
            {**SETPRIV, "seq": 1},
            {"type": "exit", "seq": 2, "time_ms": 1, "start": 1, "outcome": {"code": 0}},
        )
        agent = Agent(p.pii, run=run_id)
        agent.call(text("Fix it."))
        agent.messages += [
            {"role": "assistant", "content": [text("I never said so.")]},
            {"role": "user", "content": [result("toolu_1", "README.md")]},
        ]
        agent.send()
        agent.messages.append({"role": "user", "content": [{"type": "unknown"}]})
        assert agent.send().status_code == 400
        assert wait_until(lambda: len(p.log(run_id)) == 13)
        cast(Any, waiting)._runs.clear()
        p.end(run_id)
        whole = p.log(run_id)

    common = {"schema_version", "run_id", "sequence", "ts", "type"}
    served = {e["type"]: set(e) - common - {"model_call"} for e in whole}
    assert served == documented
    assert all(common <= set(e) for e in whole)
    assert [e["type"] for e in whole if "model_call" not in e] == [
        *("process_start", "process_exit", "gap", "gap"),
    ]


def test_the_log_says_so_when_it_could_not_be_collected(
    run_with: Callable[..., tuple[dict[str, Any], list[Entry]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("amp_sandbox_service.run_log.DRAIN_S", 0.2)
    token = tmp_path / "token"
    token.write_text("dummy-secret-0000")

    _, [unreachable, *processes] = run_with(PiiServiceRunLog("http://127.0.0.1:9", token))
    run, [without, *more] = run_with(None)

    assert run["status"] == "succeeded"
    assert unreachable["type"] == without["type"] == "gap"
    assert "could not be read" in unreachable["text"]
    assert "not recorded" in without["text"]
    for [entry] in (processes, more):
        assert (entry["type"], entry["source"]) == ("gap", "process_starts")
