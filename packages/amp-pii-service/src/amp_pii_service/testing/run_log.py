"""A scripted conversation for the run log's tests: the model, the agent in the box, and the
sandbox service that collects the entries.

It needs the workspace's test packages (the mock model, the conformance suite), which the
service does not depend on.
"""

import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

import httpx
from amp_conformance import assemble_stream, parse_sse, serve_asgi
from amp_mock_model import create_app as create_mock_app

from amp_pii_service.app import RUN_LOG
from amp_pii_service.testing import (
    Recorder,
    forwarder_headers,
    recording,
    sandbox_service_headers,
)

RUN = "20261225T093005Z-0123456789abcdef"
MODEL = "claude-haiku-5-5"
TOOLS = [{"name": "bash", "input_schema": {"type": "object"}}]

Blocks = list[dict[str, Any]]


def text(content: str) -> dict[str, Any]:
    return {"type": "text", "text": content}


def bash(call: str, command: str) -> dict[str, Any]:
    return {"type": "tool_use", "id": call, "name": "bash", "input": {"command": command}}


def result(call: str, content: Any, **more: Any) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": call, "content": content, **more}


@contextmanager
def model(*answers: Blocks) -> Generator[tuple[str, Recorder]]:
    """A model that gives these answers, one per call, whatever it is asked."""
    script = iter(answers)
    received = Recorder()
    mock = create_mock_app(fixtures=[], reply=lambda _: next(script))
    with serve_asgi(recording(mock, received)) as url:
        yield url, received


class Agent:
    """The Messages API client in a box: it sends the whole conversation with each call."""

    def __init__(self, pii: str, *, stream: bool = False, run: str = RUN) -> None:
        self._url, self._stream, self._run = pii, stream, run
        self.messages: list[dict[str, Any]] = []
        self.system: Any = "You are a coding agent."

    def call(self, *blocks: dict[str, Any]) -> dict[str, Any]:
        self.messages.append({"role": "user", "content": list(blocks)})
        answer = self.send()
        assert answer.status_code == 200, answer.text
        message = assemble_stream(parse_sse(answer.text)) if self._stream else answer.json()
        self.messages.append({"role": "assistant", "content": message["content"]})
        return message

    def send(self) -> httpx.Response:
        body = {
            "model": MODEL,
            "max_tokens": 256,
            "stream": self._stream,
            "system": self.system,
            "tools": TOOLS,
            "messages": self.messages,
        }
        return httpx.post(
            f"{self._url}/v1/messages", json=body, headers=forwarder_headers(self._run), timeout=30
        )


def read(pii: str, run: str = RUN, stream: str | None = None, after: int = 0) -> dict[str, Any]:
    answer = httpx.post(
        f"{pii}{RUN_LOG}",
        json={"run_id": run, "stream": stream, "after": after},
        headers=sandbox_service_headers(),
        timeout=30,
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


def entries(pii: str, *types: str, run: str = RUN) -> list[dict[str, Any]]:
    """The run's entries, or those of ``types``, without their time."""
    found = [{k: v for k, v in e.items() if k != "ts"} for e in read(pii, run)["entries"]]
    return [e for e in found if not types or e["type"] in types]


def wait_until(condition: Callable[[], bool], seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True
