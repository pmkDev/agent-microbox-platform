"""Shared fixtures: the mock model on an ephemeral port, reached over real HTTP."""

from collections.abc import Iterator

import httpx
import pytest
from amp_mock_model import create_app, serve

DUMMY_KEY = "dummy-secret-0000"
HEADERS = {"x-api-key": DUMMY_KEY, "anthropic-version": "2023-06-01"}


@pytest.fixture(scope="module")
def client() -> Iterator[httpx.Client]:
    with serve(create_app()) as url, httpx.Client(base_url=url, headers=HEADERS) as http:
        yield http
