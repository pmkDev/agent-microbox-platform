"""Run the container backend's Worker (``workers/sandbox``) under local ``wrangler dev``.

For the T2 tests and the lite-mode scenario runs: it needs Docker (``wrangler dev`` runs
each sandbox as a Docker container, with its egress sidecar), the Worker's pinned
packages (``npm ci`` in ``workers/sandbox``) and lite mode's host firewall
(``deploy/lite-firewall.sh install``). Without them :func:`require_t2` fails: a T2 test
that cannot run is never skipped.
"""

import contextlib
import os
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Generator, Mapping
from pathlib import Path

WORKER_DIR = Path(__file__).resolve().parents[5] / "workers" / "sandbox"
FIREWALL = Path(__file__).resolve().parents[5] / "deploy" / "lite-firewall.sh"
#: Starts wrangler dev with the guard of its egress sidecars, as ``./setup`` does (ADR-0016).
SIDECAR_GUARD = FIREWALL.with_name("lite-sidecar-guard.sh")
#: The first start builds the sandbox image and pulls the egress sidecar.
_READY_TIMEOUT_S = 900.0
#: The name part of every sandbox container and egress sidecar wrangler dev starts.
_SANDBOX_CONTAINER_FILTER = "name=-amp-sandbox-RunSandbox-"
_CONTAINERS_GONE_TIMEOUT_S = 60.0


class WorkerUnavailableError(Exception):
    """What T2 needs is missing; the message says what to do."""


def require_t2() -> None:
    """Raise :class:`WorkerUnavailableError` unless Docker, Node and the Worker's packages exist."""
    docker = shutil.which("docker")
    if (
        docker is None
        or subprocess.run([docker, "info"], capture_output=True, check=False).returncode  # noqa: S603
    ):
        raise WorkerUnavailableError(
            "T2 needs a running Docker daemon: wrangler dev runs the sandbox containers in it"
        )
    if shutil.which("npx") is None:
        raise WorkerUnavailableError("T2 needs Node.js 22 with npx for wrangler dev")
    if not (WORKER_DIR / "node_modules" / ".bin" / "wrangler").exists():
        raise WorkerUnavailableError(f"run `npm ci` in {WORKER_DIR} first (the pinned wrangler)")
    # Lite mode runs sandboxes only behind its host firewall (deploy/lite-firewall.sh); so
    # does T2, which proves it.
    firewall = subprocess.run(  # noqa: S603 - the repository's own script, fixed arguments
        [str(FIREWALL), "check"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "AMP_NON_INTERACTIVE": "1"},
    )
    if firewall.returncode != 0:
        raise WorkerUnavailableError(
            "T2 needs lite mode's host firewall: run `deploy/lite-firewall.sh install`"
            f" (as root or with sudo):\n{firewall.stdout}{firewall.stderr}"
        )


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def local_worker(
    *,
    api_token: str,
    pii_service_token: str,
    model_upstream: str,
    state_dir: Path,
    ip: str = "127.0.0.1",
    port: int | None = None,
    wrangler_environment: Mapping[str, str] | None = None,
) -> Generator[str]:
    """Start ``wrangler dev`` and yield the Worker's URL; stop it and its containers after.

    ``model_upstream`` is where the model handler sends a sandbox's model calls: the PII
    service in lite mode, a stub that records them in T2. ``api_token`` and
    ``pii_service_token`` are the Worker's secrets; they go to wrangler in an env file only
    this user can read, as ``./setup`` passes them (deploy/lite.sh), never on its command
    line. In tests they are dummies (ADR-0006). ``wrangler_environment`` is set for
    ``wrangler dev`` itself, after the sidecar guard has set its own variables.
    """
    require_t2()
    port = port or free_port(ip)
    state_dir.mkdir(parents=True, exist_ok=True)
    log = state_dir / "wrangler-dev.log"
    env_file = state_dir / "worker.env"
    env_file.touch(mode=0o600)
    env_file.chmod(0o600)
    env_file.write_text(f"API_TOKEN={api_token}\nPII_SERVICE_TOKEN={pii_service_token}\n")
    command = [
        str(SIDECAR_GUARD),
        "env",
        *(f"{name}={value}" for name, value in (wrangler_environment or {}).items()),
        str(WORKER_DIR / "node_modules" / ".bin" / "wrangler"),
        "dev",
        "--ip",
        ip,
        "--port",
        str(port),
        "--persist-to",
        str(state_dir / "persist"),
        "--env-file",
        str(env_file),
        "--var",
        f"MODEL_UPSTREAM:{model_upstream}",
    ]
    environment = {**os.environ, "WRANGLER_SEND_METRICS": "false", "CI": "true"}
    before = _sandbox_containers()
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603 - the pinned wrangler with fixed arguments
            command,
            cwd=WORKER_DIR,
            stdout=output,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=environment,
            start_new_session=True,
        )
    url = f"http://{ip}:{port}"
    try:
        _wait_until_ready(url, process, log)
        yield url
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGINT)
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        # The guard notices within seconds that wrangler is gone; do not wait for it.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        # wrangler dev stops a sandbox's container but can leave its egress sidecar
        # running, port published, after it exits. Remove what this run started, and
        # only that: containers that were there before belong to someone else.
        _remove_containers(_sandbox_containers() - before)


def _sandbox_containers() -> set[str]:
    """The ids of every sandbox container and egress sidecar, running or not."""
    listed = subprocess.run(  # noqa: S603 - docker with fixed arguments
        ["docker", "ps", "--all", "--quiet", "--no-trunc", "--filter", _SANDBOX_CONTAINER_FILTER],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return set(listed.stdout.split())


def _remove_containers(ids: set[str]) -> None:
    """Remove the containers and wait until Docker no longer lists them."""
    if not ids:
        return
    subprocess.run(  # noqa: S603 - docker with container ids it listed itself
        ["docker", "rm", "--force", *sorted(ids)],  # noqa: S607
        capture_output=True,
        check=False,
    )
    deadline = time.monotonic() + _CONTAINERS_GONE_TIMEOUT_S
    while left := ids & _sandbox_containers():
        if time.monotonic() > deadline:
            raise RuntimeError(f"Docker did not remove the sandbox containers {sorted(left)}")
        time.sleep(0.5)


def _wait_until_ready(url: str, process: subprocess.Popen[bytes], log: Path) -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise WorkerUnavailableError(f"wrangler dev exited:\n{_tail(log)}")
        with (
            contextlib.suppress(urllib.error.URLError, OSError),
            urllib.request.urlopen(f"{url}/healthz", timeout=5) as answer,  # noqa: S310
        ):
            if answer.status == 200:
                return
        time.sleep(2)
    raise WorkerUnavailableError(
        f"wrangler dev did not answer within {_READY_TIMEOUT_S} s:\n{_tail(log)}"
    )


def _tail(log: Path, lines: int = 60) -> str:
    return "\n".join(log.read_text(errors="replace").splitlines()[-lines:])
