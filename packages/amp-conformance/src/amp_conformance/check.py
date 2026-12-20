"""Run a case through a hop chain and directly against its upstream, and compare."""

import json
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from difflib import unified_diff
from typing import Any

import httpx

from amp_conformance.cases import COUNT_TOKENS, Case
from amp_conformance.chain import HopChain
from amp_conformance.errors import ConformanceError, require
from amp_conformance.streams import assemble_stream, parse_sse

TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class Exchange:
    """One request and what came back: the JSON body, or the message a stream assembled to."""

    endpoint: str
    status: int
    headers: httpx.Headers
    body: dict[str, Any]
    streamed: bool


Normalize = Callable[[Exchange], dict[str, Any]]


def send(
    base_url: str,
    headers: Mapping[str, str],
    endpoint: str,
    body: dict[str, Any],
    verify: ssl.SSLContext | bool = True,
    timeout: float = TIMEOUT_SECONDS,
) -> Exchange:
    """POST ``body`` to ``endpoint`` and decode the answer; a stream must be well-formed."""
    with httpx.Client(
        base_url=base_url, headers=dict(headers), timeout=timeout, verify=verify
    ) as http:
        response = http.post(endpoint, json=body)
    content_type = response.headers.get("content-type", "")
    if response.status_code == 200 and body.get("stream"):
        require(
            content_type.startswith("text/event-stream"),
            f"{endpoint}: a streaming request got {content_type!r}, not an event stream",
        )
        message = assemble_stream(parse_sse(response.text))
        return Exchange(endpoint, response.status_code, response.headers, message, streamed=True)
    require(
        content_type.startswith("application/json"),
        f"{endpoint}: got {response.status_code} with {content_type!r}, not JSON",
    )
    decoded = response.json()
    require(isinstance(decoded, dict), f"{endpoint}: the body is not a JSON object")
    return Exchange(endpoint, response.status_code, response.headers, decoded, streamed=False)


def normalize_block(block: dict[str, Any]) -> dict[str, Any]:
    """The parts of a content block a hop must preserve."""
    if block.get("type") == "text":
        return {"type": "text", "text": block.get("text")}
    if block.get("type") == "tool_use":
        return {
            "type": "tool_use",
            "id": block.get("id"),
            "name": block.get("name"),
            "input": block.get("input"),
        }
    return block


def normalize_exchange(exchange: Exchange) -> dict[str, Any]:
    """The parts of an answer a hop must preserve.

    Ids, the model name and hop-local headers may differ; content, tool calls, stop
    reason, usage counts, error types and ``retry-after`` may not.
    """
    body = exchange.body
    if exchange.status != 200:
        error = body.get("error", {})
        return {
            "status": exchange.status,
            "type": body.get("type"),
            "error": {"type": error.get("type"), "message": error.get("message")},
            "retry_after": exchange.headers.get("retry-after"),
        }
    if exchange.endpoint == COUNT_TOKENS:
        return {"status": 200, "input_tokens": body.get("input_tokens")}
    usage = body.get("usage", {})
    return {
        "status": 200,
        "streamed": exchange.streamed,
        "type": body.get("type"),
        "role": body.get("role"),
        "content": [normalize_block(block) for block in body.get("content", [])],
        "stop_reason": body.get("stop_reason"),
        "stop_sequence": body.get("stop_sequence"),
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
        },
    }


def run_case(
    base_url: str,
    headers: Mapping[str, str],
    case: Case,
    verify: ssl.SSLContext | bool = True,
    timeout: float = TIMEOUT_SECONDS,
) -> list[Exchange]:
    """Every turn of ``case`` against one base URL."""
    turns: list[Exchange] = []
    body = case.body
    while True:
        exchange = send(base_url, headers, case.endpoint, body, verify, timeout)
        turns.append(exchange)
        if case.follow_up is None or len(turns) > 1 or exchange.status != 200:
            return turns
        body = case.follow_up(body, exchange.body)


def check_expectations(case: Case, last: Exchange) -> None:
    """The last turn gave what the case is written to produce."""
    require(
        last.status == case.expect_status,
        f"{case.name}: status {last.status}, expected {case.expect_status}: {last.body}",
    )
    if case.expect_stop_reason is not None:
        stop_reason = last.body.get("stop_reason")
        require(
            stop_reason == case.expect_stop_reason,
            f"{case.name}: stop_reason {stop_reason!r}, expected {case.expect_stop_reason!r}",
        )
    if case.expect_error_type is not None:
        require(last.body.get("type") == "error", f"{case.name}: not an error body: {last.body}")
        error_type = last.body.get("error", {}).get("type")
        require(
            error_type == case.expect_error_type,
            f"{case.name}: error type {error_type!r}, expected {case.expect_error_type!r}",
        )


def check_case(chain: HopChain, case: Case, normalize: Normalize = normalize_exchange) -> None:
    """Fail unless ``case`` gives the same normalized result through ``chain`` and directly."""
    direct = run_case(chain.upstream_url, chain.upstream_headers, case, timeout=chain.timeout)
    check_expectations(case, direct[-1])
    verify = (
        ssl.create_default_context(cafile=str(chain.entry_ca))
        if chain.entry_ca is not None
        else True
    )
    through = run_case(chain.entry_url, chain.entry_headers, case, verify, chain.timeout)
    check_expectations(case, through[-1])
    expected = [normalize(turn) for turn in direct]
    actual = [normalize(turn) for turn in through]
    if actual != expected:
        diff = "\n".join(
            unified_diff(
                json.dumps(expected, indent=1, sort_keys=True).splitlines(),
                json.dumps(actual, indent=1, sort_keys=True).splitlines(),
                "direct to the upstream",
                "through the chain",
                lineterm="",
            )
        )
        raise ConformanceError(
            f"{case.name}: the chain {chain.name or chain.entry_url} answers unlike its "
            f"upstream:\n{diff}"
        )
