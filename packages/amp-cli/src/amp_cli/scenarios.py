"""Scenario runs: ``amp run <scenario>`` against a deployed platform (spec seam 3).

Scenario (c), the PII round trip; scenarios (a), (b) and (d) run through the sandbox
service and are in :mod:`amp_cli.sandbox_scenarios`. It calls the PII service the way a
forwarder does (the pod's audience-bound service-account token and ``X-Run-Id``) with a
message that holds planted, invented PII, against the mock model's echo. The mock answers
with the text it received, plain and base64-encoded; the PII service re-identifies the
plain copy and cannot touch the encoded one. So one answer shows both halves:

- what the model received holds no planted value, only pseudonyms of the right types;
- what the caller gets back holds every planted value again.

The result is a JSON document without the planted values or the pseudonyms' random tags,
so it is stable from run to run and can be committed as evidence.
"""

import base64
import binascii
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

import httpx2

API_VERSION = "2023-06-01"
MODEL = "claude-haiku-5-5"
ECHO_PREFIX = "Echo: "
_ENCODED = re.compile(r"\nReceived \(base64\): ([A-Za-z0-9+/=]+)\Z")
# The PII service's pseudonym grammar, [[<ENTITY_TYPE>_<tag>]] (GLOSSARY, Pseudonym).
_MODES = ("json", "streaming")
PSEUDONYM = re.compile(r"\[\[([A-Z][A-Z_]*)_([23456789abcdefghjkmnpqrstuvwxyz]{6})\]\]")

#: Scenario (c): the visitor's text, at most 500 characters. Every value is invented.
PII_TEXT = (
    "Please send the contract to Erika Mustermann (erika.mustermann@example.com, "
    "+49 30 12345678) and the invoice to Jonas Weber. Bitte überweisen Sie den Betrag "
    "auf DE89 3704 0044 0532 0130 00."
)
PII_PLANTED: Mapping[str, str] = {
    "Erika Mustermann": "PERSON",
    "erika.mustermann@example.com": "EMAIL_ADDRESS",
    "+49 30 12345678": "PHONE_NUMBER",
    "Jonas Weber": "PERSON",
    "DE89 3704 0044 0532 0130 00": "IBAN_CODE",
}


class ScenarioError(Exception):
    """The platform could not be asked: unreachable, or an answer of the wrong shape."""


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool

    def as_json(self) -> dict[str, object]:
        return {"name": self.name, "passed": self.passed}


def _message(stream: bool) -> dict[str, object]:
    return {
        "model": MODEL,
        "max_tokens": 512,
        "stream": stream,
        "messages": [{"role": "user", "content": ECHO_PREFIX + PII_TEXT}],
    }


def _streamed_text(body: str) -> str:
    """The text of a streamed answer: its ``text_delta`` pieces in order."""
    pieces: list[str] = []
    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        event = cast(dict[str, object], json.loads(line.removeprefix("data: ")))
        if event.get("type") == "error":
            raise ScenarioError(f"the stream ended with an error event: {event.get('error')}")
        delta = event.get("delta")
        if event.get("type") == "content_block_delta" and isinstance(delta, dict):
            delta = cast(dict[str, object], delta)
            if delta.get("type") == "text_delta":
                pieces.append(str(delta.get("text", "")))
    return "".join(pieces)


def _json_text(body: str) -> str:
    message = cast(dict[str, object], json.loads(body))
    blocks = cast(list[dict[str, object]], message.get("content", []))
    return "".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")


def _ask(http: httpx2.Client, headers: Mapping[str, str], *, stream: bool) -> str:
    """The text the caller gets back for the scenario's message."""
    try:
        response = http.post("/v1/messages", headers=dict(headers), json=_message(stream))
    except httpx2.TransportError as error:
        raise ScenarioError(f"cannot reach the PII service: {error}") from error
    if response.status_code != 200:
        raise ScenarioError(f"the PII service answered {response.status_code}: {response.text}")
    try:
        return _streamed_text(response.text) if stream else _json_text(response.text)
    except (ValueError, TypeError) as error:
        raise ScenarioError(f"the answer is not a Messages API answer: {error}") from error


def _split(answer: str) -> tuple[str, str]:
    """The mock's echo, cut into what the caller got back and what the model received.

    The received copy is the base64 line at the end of the echo, which no hop changes.
    """
    match = _ENCODED.search(answer)
    if match is None:
        raise ScenarioError("the answer is not the mock model's echo (is the upstream the mock?)")
    try:
        received = base64.b64decode(match.group(1), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError) as error:
        raise ScenarioError(f"the echo's encoded copy does not decode: {error}") from error
    return answer[: match.start()], received


def _without_tags(text: str) -> str:
    return PSEUDONYM.sub(lambda m: f"[[{m.group(1)}_······]]", text)


def pii_round_trip(http: httpx2.Client, *, token: str, run_id: str) -> dict[str, object]:
    """Run scenario (c) through the PII service at ``http``'s base URL.

    ``token`` is the caller's service-account token, ``run_id`` names the session. The
    same message goes once as JSON and once streamed, in the same session.
    """
    headers = {
        "authorization": f"Bearer {token}",
        "x-run-id": run_id,
        "anthropic-version": API_VERSION,
        "content-type": "application/json",
    }
    echoes = {mode: _split(_ask(http, headers, stream=mode == "streaming")) for mode in _MODES}
    returned = {mode: echo[0] for mode, echo in echoes.items()}
    received = {mode: echo[1] for mode, echo in echoes.items()}
    seen = received["json"]
    planted_types = Counter(PII_PLANTED.values())
    seen_types = Counter(m.group(1) for m in PSEUDONYM.finditer(seen))
    checks = [
        Check(
            "the model received no planted value",
            not any(value in text for value in PII_PLANTED for text in received.values()),
        ),
        Check(
            "the model received a pseudonym for every planted value",
            all(seen_types[kind] >= count for kind, count in planted_types.items()),
        ),
        Check("the answer holds every planted value again (json)", returned["json"] == PII_TEXT),
        Check(
            "the answer holds every planted value again (streaming)",
            returned["streaming"] == PII_TEXT,
        ),
        Check(
            "pseudonyms are stable within the session",
            received["json"] == received["streaming"],
        ),
    ]
    return {
        "scenario": "pii-round-trip",
        "passed": all(check.passed for check in checks),
        "checks": [check.as_json() for check in checks],
        "planted": dict(sorted(planted_types.items())),
        "seen_by_model": dict(sorted(seen_types.items())),
        "model_received": _without_tags(seen),
    }


Scenario = Callable[..., dict[str, object]]
SCENARIOS: Mapping[str, Scenario] = {"pii-round-trip": pii_round_trip}
