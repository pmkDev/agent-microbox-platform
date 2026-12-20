"""A hop chain: where requests enter, and the upstream they reach at the end."""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from amp_common.ids import DUMMY_CREDENTIAL
from amp_mock_model import create_app, serve

DUMMY_KEY = DUMMY_CREDENTIAL
ANTHROPIC_VERSION = "2023-06-01"


def default_headers() -> dict[str, str]:
    """Headers of a Messages API client holding a dummy key."""
    return {"x-api-key": DUMMY_KEY, "anthropic-version": ANTHROPIC_VERSION}


@dataclass(frozen=True)
class HopChain:
    """Zero or more hops in front of an upstream, each addressable by URL.

    ``entry_url`` is where requests enter the chain (the upstream itself for zero hops).
    ``upstream_url`` is the upstream reached directly, for the comparison. Each side has
    its own headers, because hops may expect different credentials than the upstream.
    ``entry_ca`` is a PEM CA file to verify an https entry against instead of the system's
    CAs, for a hop that serves TLS with a test certificate (the forwarder).
    ``timeout`` bounds each request, in seconds; a real model needs more than the mock.
    """

    entry_url: str
    upstream_url: str
    entry_headers: Mapping[str, str] = field(default_factory=default_headers)
    upstream_headers: Mapping[str, str] = field(default_factory=default_headers)
    name: str = ""
    entry_ca: Path | None = None
    timeout: float = 30.0


@contextmanager
def mock_upstream(**create_app_options: Any) -> Generator[str]:
    """Serve the mock model on an ephemeral port and yield its base URL."""
    with serve(create_app(**create_app_options)) as url:
        yield url
