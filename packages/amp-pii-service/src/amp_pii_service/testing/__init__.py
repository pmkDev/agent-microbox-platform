"""Test support for the PII service at its HTTP seam (T1).

Static callers and their dummy tokens, upstreams that record what they received, an echo
upstream that repeats what it was told, and the key proxy started as its real binary.
Nothing here is used by the service itself.
"""

import json
import shutil
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from amp_common.ids import DUMMY_CREDENTIAL
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from amp_pii_service.auth import Caller, StaticVerifier

DUMMY_KEY = DUMMY_CREDENTIAL
FORWARDER_TOKEN = "dummy-forwarder-token-0000"  # noqa: S105 - a dummy test token
RAG_AGENT_TOKEN = "dummy-rag-agent-token-0000"  # noqa: S105 - a dummy test token
SANDBOX_SERVICE_TOKEN = "dummy-sandbox-service-token-0000"  # noqa: S105 - a dummy test token
FORWARDER = Caller(principal="system:serviceaccount:amp-runs:forwarder", kind="forwarder")
RAG_AGENT = Caller(principal="system:serviceaccount:amp:rag-agent", kind="rag-agent")
SANDBOX_SERVICE = Caller(
    principal="system:serviceaccount:amp:amp-sandbox-service", kind="sandbox-service"
)
API_VERSION = "2023-06-01"
_STARTUP_SECONDS = 30.0

#: ``serve_pii(upstream, **create_app_options)``: the PII service in front of ``upstream``.
ServePii = Callable[..., AbstractContextManager[str]]


def static_verifier() -> StaticVerifier:
    """A verifier that knows every caller's dummy token."""
    return StaticVerifier(
        {
            FORWARDER_TOKEN: FORWARDER,
            RAG_AGENT_TOKEN: RAG_AGENT,
            SANDBOX_SERVICE_TOKEN: SANDBOX_SERVICE,
        }
    )


def forwarder_headers(run_id: str) -> dict[str, str]:
    """What a forwarder sends: its service-account token, the run id and the API version."""
    return {
        "authorization": f"Bearer {FORWARDER_TOKEN}",
        "x-run-id": run_id,
        "anthropic-version": API_VERSION,
    }


def rag_agent_headers(session: str, visitor: str | None = None) -> dict[str, str]:
    """What the RAG agent sends: its token, its chat session and, optionally, the visitor."""
    headers = {
        "authorization": f"Bearer {RAG_AGENT_TOKEN}",
        "x-amp-session": session,
        "anthropic-version": API_VERSION,
    }
    if visitor is not None:
        headers["x-amp-visitor"] = visitor
    return headers


def sandbox_service_headers() -> dict[str, str]:
    """What the sandbox service sends when it collects a run's log: its token."""
    return {"authorization": f"Bearer {SANDBOX_SERVICE_TOKEN}"}


@dataclass
class Recorder:
    """The requests an upstream received: JSON bodies and headers, in order."""

    bodies: list[dict[str, Any]] = field(default_factory=lambda: [])
    headers: list[dict[str, str]] = field(default_factory=lambda: [])

    def text(self) -> str:
        """Everything the upstream received, as one string to search for planted values."""
        return json.dumps({"bodies": self.bodies, "headers": self.headers}, ensure_ascii=False)


def recording(app: Any, recorder: Recorder) -> Any:
    """Wrap an ASGI app so that every HTTP request's body and headers are recorded."""

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        recorder.headers.append(
            {name.decode("latin-1"): value.decode("latin-1") for name, value in scope["headers"]}
        )
        try:
            recorder.bodies.append(json.loads(body))
        except ValueError:
            recorder.bodies.append({"unparsed": body.decode("utf-8", "replace")})
        replayed = False

        async def replay() -> Any:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await app(scope, replay, send)

    return wrapped


def last_user_text(body: dict[str, Any]) -> str:
    """The text of the last user message: text blocks and tool results, joined by spaces."""
    message = next(m for m in reversed(body["messages"]) if m["role"] == "user")
    content = message["content"]
    if isinstance(content, str):
        return content
    texts: list[str] = []
    for block in content:
        if block["type"] == "text":
            texts.append(block["text"])
        elif block["type"] == "tool_result":
            inner = block["content"]
            texts.append(inner if isinstance(inner, str) else " ".join(b["text"] for b in inner))
    return " ".join(texts)


def echo_app() -> Starlette:
    """An upstream that answers with what it was told: as text and inside a tool call's input.

    ``count_tokens`` answers with the number of characters of the last user message.
    Errors echo the message too: a request whose last user text starts with ``Fail:``
    gets a 400 whose error message repeats it.
    """

    async def messages(request: Request) -> JSONResponse:
        body = await request.json()
        said = last_user_text(body)
        if said.startswith("Fail:"):
            return JSONResponse(
                {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": f"cannot do {said}"},
                },
                status_code=400,
            )
        return JSONResponse(
            {
                "id": "msg_echo_0001",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [
                    {"type": "text", "text": f"You said: {said}"},
                    {
                        "type": "tool_use",
                        "id": "toolu_echo_0001",
                        "name": "remember",
                        "input": {"note": said, "nested": {"items": [said, 7]}},
                    },
                ],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
            headers={"request-id": "req_echo_0001"},
        )

    async def count_tokens(request: Request) -> JSONResponse:
        return JSONResponse({"input_tokens": len(last_user_text(await request.json()))})

    return Starlette(
        routes=[
            Route("/v1/messages", messages, methods=["POST"]),
            Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
        ]
    )


def build_key_proxy(repository: Path) -> Path:
    """Build the key proxy with cargo and return the path of its executable."""
    cargo = shutil.which("cargo")
    assert cargo is not None, "cargo is required: the key proxy is built from source"
    result = subprocess.run(  # noqa: S603 (fixed arguments, cargo from PATH)
        [cargo, "build", "--locked", "--package", "key-proxy", "--message-format=json"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if (
            message.get("reason") == "compiler-artifact"
            and message.get("executable")
            and message["target"]["name"] == "key-proxy"
        ):
            return Path(message["executable"])
    raise AssertionError(f"cargo built no key-proxy executable:\n{result.stderr}")


def _wait_until_listening(process: subprocess.Popen[bytes], log: Path) -> str:
    deadline = time.monotonic() + _STARTUP_SECONDS
    while time.monotonic() < deadline:
        for line in log.read_text().splitlines():
            event = json.loads(line)
            if event.get("event") == "listening":
                return f"http://{event['addr']}"
        if process.poll() is not None:
            raise AssertionError(f"the key proxy exited: {log.read_text()}")
        time.sleep(0.05)
    raise AssertionError(f"the key proxy did not start: {log.read_text()}")


@contextmanager
def key_proxy_in_front_of(
    upstream: str,
    repository: Path,
    directory: Path,
    *,
    name: str = "mock",
    count_tokens: bool = True,
    credential: bool = True,
) -> Generator[str]:
    """Start the key proxy in front of ``upstream``, holding the dummy credential.

    ``credential=False`` and ``count_tokens=False`` configure it as for Ollama: no
    credential to inject, and ``count_tokens`` refused without forwarding.
    """
    binary = build_key_proxy(repository)
    config_text = (
        f'listen = "127.0.0.1:0"\n\n'
        f'[upstream]\nname = "{name}"\nurl = "{upstream}"\n'
        f"count_tokens = {str(count_tokens).lower()}\n"
    )
    if credential:
        credential_file = directory / "credential"
        credential_file.write_text(f"{DUMMY_KEY}\n")
        config_text += f'\n[credential]\nfile = "{credential_file}"\nheader = "x-api-key"\n'
    config = directory / "config.toml"
    config.write_text(config_text)
    log = directory / "key-proxy.log"
    with log.open("wb") as sink:
        process = subprocess.Popen(  # noqa: S603 (the binary cargo just built)
            [binary, "--config", config], stdout=sink, stderr=sink
        )
    try:
        yield _wait_until_listening(process, log)
    finally:
        process.terminate()
        process.wait(timeout=10)


@dataclass(frozen=True)
class ModelPath:
    """The key proxy in front of the mock model, which records what it received."""

    key_proxy_url: str
    mock_url: str
    received: Recorder
