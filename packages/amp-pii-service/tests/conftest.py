"""Shared fixtures: the real detector, the key proxy binary, and upstreams that record requests.

Every test talks to the PII service over HTTP, the way a forwarder or the RAG agent does
(seam 1, the Messages API hop). What reached the upstream is read from the upstream's
own record of the requests it received, never from inside the service.
"""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from amp_conformance import serve_asgi
from amp_mock_model import create_app as create_mock_app
from amp_pii_service.app import create_app
from amp_pii_service.detection import Detector, PresidioDetector
from amp_pii_service.mapping import InMemoryMappingStore
from amp_pii_service.models import default_models_dir, install
from amp_pii_service.testing import (
    DUMMY_KEY,
    ModelPath,
    Recorder,
    ServePii,
    echo_app,
    key_proxy_in_front_of,
    recording,
    static_verifier,
)

REPOSITORY = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def detector() -> Detector:
    """The deployed detector: Presidio with the pinned spaCy models for German and English.

    The models are installed (downloaded and checked against their pinned SHA-256) into
    ``AMP_SPACY_MODELS_DIR`` or the user's cache on first use.
    """
    models_dir = default_models_dir()
    install(models_dir)
    return PresidioDetector(models_dir)


@pytest.fixture(scope="session")
def serve_pii(detector: Detector) -> ServePii:
    """``serve_pii(upstream, **options)`` serves the PII service in front of ``upstream``.

    Options are those of :func:`amp_pii_service.app.create_app`. By default the mapping
    store is in memory and callers authenticate with the static test tokens.
    """

    @contextmanager
    def serve(upstream: str, **options: Any) -> Generator[str]:
        options.setdefault("store", InMemoryMappingStore(ttl_seconds=3600))
        options.setdefault("verifier", static_verifier())
        options.setdefault("detector", detector)
        with serve_asgi(create_app(upstream_url=upstream, **options)) as url:
            yield url

    return serve


@pytest.fixture
def echo_upstream() -> Iterator[tuple[str, Recorder]]:
    """The echo upstream on an ephemeral port, and its record of what it received."""
    recorder = Recorder()
    with serve_asgi(recording(echo_app(), recorder)) as url:
        yield url, recorder


@pytest.fixture(scope="session")
def model_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ModelPath]:
    """The key proxy binary in front of the recording mock model, which needs the dummy key."""
    recorder = Recorder()
    mock = recording(create_mock_app(api_key=DUMMY_KEY), recorder)
    with (
        serve_asgi(mock) as mock_url,
        key_proxy_in_front_of(
            mock_url, REPOSITORY, tmp_path_factory.mktemp("key-proxy")
        ) as key_proxy_url,
    ):
        yield ModelPath(key_proxy_url=key_proxy_url, mock_url=mock_url, received=recorder)
