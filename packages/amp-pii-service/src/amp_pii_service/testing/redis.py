"""The PII service's Redis as it is deployed, for what fakeredis cannot show: memory.

The image is the one the chart of the helmfile's release ``amp-pii-redis`` runs, with the
configuration of ``deploy/values/pii-redis.yaml``, started with Docker (as the drift rules'
tests start promtool). Without Docker the tests that need it fail: they never skip.
"""

import re
import shutil
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import OutOfMemoryError

DEPLOY = Path(__file__).resolve().parents[5] / "deploy"
#: What version 0.42.11 of the chart cloudpirates/redis runs by default (its values.yaml).
CHART_VERSION = "0.42.11"
IMAGE = (
    "docker.io/library/redis:8.12.2"
    "@sha256:f0f308ce3b9a22a57e11df9e8d7fdfc48daf4351c3ca3d2c017a2fb0e9df071a"
)
_RELEASE = re.compile(r"- name: amp-pii-redis\n(?:    .*\n)*?    version: (\S+)\n")
_CONTENT = re.compile(r"^  content: \|\n((?:    .*\n|\n)+)", re.MULTILINE)


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=300)  # noqa: S603


def _configuration() -> str:
    found = _CONTENT.search((DEPLOY / "values" / "pii-redis.yaml").read_text(encoding="utf-8"))
    assert found is not None, "deploy/values/pii-redis.yaml: no config.content"
    return dedent(found.group(1))


@contextmanager
def deployed_redis(directory: Path) -> Generator[str]:
    """The URL of a fresh one. ``directory`` is for its configuration file."""
    release = _RELEASE.search((DEPLOY / "helmfile.yaml").read_text(encoding="utf-8"))
    assert release is not None, "deploy/helmfile.yaml: no release amp-pii-redis"
    assert release.group(1) == CHART_VERSION, "take the image of the new chart's values.yaml"
    docker = shutil.which("docker")
    if docker is None or _run(docker, "info").returncode:
        pytest.fail("these tests need Docker, for the Redis that AMP deploys")
    configuration = directory / "redis.conf"
    configuration.write_text(_configuration(), encoding="utf-8")
    configuration.chmod(0o644)
    started = _run(
        docker, "run", "--detach", "--rm", "--publish", "127.0.0.1::6379", "--memory", "512m",
        "--volume", f"{configuration}:/redis.conf:ro", IMAGE, "redis-server", "/redis.conf",
    )  # fmt: skip
    if started.returncode != 0:
        pytest.fail(f"cannot start {IMAGE}: {started.stderr.strip()}")
    container = started.stdout.strip()
    try:
        port = _run(docker, "port", container, "6379/tcp").stdout.split(":")[-1].strip()
        url = f"redis://127.0.0.1:{port}/0"
        with client(url) as redis:
            _wait_for(redis)
        yield url
    finally:
        _run(docker, "rm", "--force", container)


def client(url: str) -> Any:
    """A synchronous client, for the test itself."""
    # redis-py leaves from_url's connection keyword arguments untyped.
    redis_class: Any = Redis
    return redis_class.from_url(url, decode_responses=True)


def _wait_for(redis: Any, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            redis.ping()
            return
        except RedisConnectionError:
            if time.monotonic() > deadline:
                pytest.fail(f"{IMAGE} did not become ready in {timeout:.0f} s")
            time.sleep(0.2)


def fill(redis: Any) -> None:
    """Put something else into it until it takes no more."""
    size = 64 * 1024 * 1024
    number = 0
    while size > 512:
        try:
            redis.setrange(f"filler:{number}", size, "x")
            number += 1
        except OutOfMemoryError:
            size //= 2
    for number in range(100_000):
        try:
            redis.set(f"small:{number}", "x")
        except OutOfMemoryError:
            return
    raise AssertionError("Redis still takes more")


def used_mib(redis: Any) -> float:
    return redis.info("memory")["used_memory"] / (1024 * 1024)
