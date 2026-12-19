"""Deterministic Messages API server with scripted replies.

The mock model is AMP's default upstream locally and in CI. It speaks a subset of the
Anthropic Messages API wire format: ``POST /v1/messages`` (plain and SSE streaming, with
text and tool use), ``POST /v1/messages/count_tokens`` and Anthropic's error responses.
A reply is selected by a fingerprint of the last user message (or, for a message with
the PII service's pseudonyms in it, by the scripted text it equals with each pseudonym
read as some words), or computed by a reply function a test gives it; every scripted
reply is invented. The packaged script also answers the RAG eval's questions. Served as a
process, it echoes messages that start with ``Echo: `` (:func:`echo_reply`), for the PII
round trip.
"""

from amp_mock_model.app import DEFAULT_TEXT, ECHO_PREFIX, create_app, echo_reply
from amp_mock_model.fixtures import Fixture, ScriptedError, default_fixtures, fingerprint
from amp_mock_model.server import serve
from amp_mock_model.tokens import count_tokens

__all__ = [
    "DEFAULT_TEXT",
    "ECHO_PREFIX",
    "Fixture",
    "ScriptedError",
    "count_tokens",
    "create_app",
    "default_fixtures",
    "echo_reply",
    "fingerprint",
    "serve",
]
