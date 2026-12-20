"""``python -m amp_mock_model`` serves the mock model on the given port."""

import socket
import subprocess
import sys
import time

import httpx


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_the_module_serves_the_mock_model_on_a_port() -> None:
    port = free_port()
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "amp_mock_model", "--host", "127.0.0.1", "--port", str(port)]
    )
    try:
        url = f"http://127.0.0.1:{port}/v1/messages/count_tokens"
        request = {"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "Hi"}]}
        deadline = time.monotonic() + 15
        while True:
            try:
                response = httpx.post(
                    url, json=request, headers={"anthropic-version": "2023-06-01"}
                )
                break
            except httpx.ConnectError:
                assert process.poll() is None, "the mock model exited"
                assert time.monotonic() < deadline, "the mock model did not start"
                time.sleep(0.05)
        assert response.json() == {"input_tokens": 1}
    finally:
        process.terminate()
        process.wait(10)
