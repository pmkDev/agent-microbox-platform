"""The hop conformance suite through the key proxy (the Rust binary) in front of the mock model.

The mock requires the proxy's dummy credential, and the caller presents a different one, so
every passing case also proves that the proxy replaced the caller's credential with its own.
"""

import json
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from amp_conformance import (
    DUMMY_KEY,
    ConformanceSuite,
    HopChain,
    ask,
    default_headers,
    mock_upstream,
)

CRATE = Path(__file__).resolve().parents[2]
CALLER_KEY = "caller-dummy-1111"
STARTUP_SECONDS = 30.0


def build_key_proxy() -> Path:
    """Build the key proxy with cargo and return the path of its executable."""
    cargo = shutil.which("cargo")
    assert cargo is not None, "cargo is required: the key proxy is built from source"
    result = subprocess.run(  # noqa: S603 (fixed arguments, cargo from PATH)
        [cargo, "build", "--locked", "--package", "key-proxy", "--message-format=json"],
        cwd=CRATE,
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


@dataclass(frozen=True)
class RunningKeyProxy:
    entry_url: str
    upstream_url: str
    log: Path


def wait_until_listening(process: subprocess.Popen[bytes], log: Path) -> str:
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline:
        for line in log.read_text().splitlines():
            event = json.loads(line)
            if event.get("event") == "listening":
                return f"http://{event['addr']}"
        if process.poll() is not None:
            raise AssertionError(f"the key proxy exited: {log.read_text()}")
        time.sleep(0.05)
    raise AssertionError(f"the key proxy did not start: {log.read_text()}")


@pytest.fixture(scope="class")
def key_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RunningKeyProxy]:
    binary = build_key_proxy()
    directory = tmp_path_factory.mktemp("key-proxy")
    credential = directory / "credential"
    credential.write_text(f"{DUMMY_KEY}\n")
    with mock_upstream(api_key=DUMMY_KEY) as upstream:
        config = directory / "config.toml"
        config.write_text(
            f'listen = "127.0.0.1:0"\n\n'
            f'[upstream]\nname = "mock"\nurl = "{upstream}"\ncount_tokens = true\n\n'
            f'[credential]\nfile = "{credential}"\nheader = "x-api-key"\n'
        )
        log = directory / "key-proxy.log"
        with log.open("wb") as sink:
            process = subprocess.Popen(  # noqa: S603 (the binary cargo just built)
                [binary, "--config", config], stdout=sink, stderr=sink
            )
        try:
            entry = wait_until_listening(process, log)
            yield RunningKeyProxy(entry_url=entry, upstream_url=upstream, log=log)
        finally:
            process.terminate()
            process.wait(timeout=10)


class TestKeyProxy(ConformanceSuite):
    @pytest.fixture(scope="class")
    @classmethod
    def hop_chain(cls, key_proxy: RunningKeyProxy) -> HopChain:
        caller = {
            **default_headers(),
            "x-api-key": CALLER_KEY,
            "authorization": f"Bearer {CALLER_KEY}",
        }
        return HopChain(
            name="key proxy -> mock",
            entry_url=key_proxy.entry_url,
            upstream_url=key_proxy.upstream_url,
            entry_headers=caller,
        )

    def test_the_logs_never_show_a_credential(
        self, hop_chain: HopChain, key_proxy: RunningKeyProxy
    ) -> None:
        with httpx.Client(base_url=hop_chain.entry_url, headers=dict(hop_chain.entry_headers)) as c:
            assert c.post("/v1/messages", json=ask("Say hello.")).status_code == 200
            assert c.post("/v1/messages", json=ask("Say hello.", stream=True)).status_code == 200

        lines = [json.loads(line) for line in key_proxy.log.read_text().splitlines()]
        requests = [line for line in lines if line["event"] == "request"]
        assert len(requests) >= 2
        assert requests[-1]["input_tokens"] is not None
        assert requests[-1]["output_tokens"] is not None
        text = key_proxy.log.read_text()
        assert DUMMY_KEY not in text
        assert CALLER_KEY not in text
