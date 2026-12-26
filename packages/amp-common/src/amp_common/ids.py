"""Identifiers and the dummy credential, for every AMP service written in Python.

They are repeated on purpose in the other languages (the Rust forwarder and key proxy,
the shell scripts of ./setup): each service validates what it receives on its own, and
none trusts another to have checked it (docs/limits.md). Within Python they live here.
"""

import re
import secrets
from datetime import UTC, datetime

#: A run id as agent-microbox and the sandbox service make it: the run's UTC start second
#: and 64 random bits, ``20261220T093005Z-0123456789abcdef``.
RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{16}", re.ASCII)

_STARTED = "%Y%m%dT%H%M%SZ"

#: A session id the PII service and the RAG agent accept: a run id (``X-Run-Id``) or a
#: chat session (``X-Amp-Session``, the RAG agent's ``session``).
SESSION_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")

#: The only model credential that exists outside the key proxy's real secret: the
#: placeholder ./setup creates, the key a boxed agent holds, and every test's key.
DUMMY_CREDENTIAL = "dummy-secret-0000"


def new_run_id(now: datetime | None = None) -> str:
    """A new run id (:data:`RUN_ID`), started at ``now`` (default: the current time)."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return f"{moment:{_STARTED}}-{secrets.token_hex(8)}"


def started_at(run_id: str) -> datetime | None:
    """The second in which the run ``run_id`` was started; None when this is no run's id."""
    if RUN_ID.fullmatch(run_id) is None:
        return None
    try:
        return datetime.strptime(run_id.partition("-")[0], _STARTED).replace(tzinfo=UTC)
    except ValueError:
        return None
