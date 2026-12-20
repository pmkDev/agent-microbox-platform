"""``amp-sandbox-service``: serve the sandbox service with uvicorn.

The agent definition file is the only source of agent definitions; in the cluster
it is the mounted ConfigMap. ``--backend fake`` (T1) or ``--backend container`` (lite
mode: the Worker in ``workers/sandbox``, under ``wrangler dev`` locally); the microVM
backend joins later behind the same option.
"""

import argparse
from pathlib import Path

import uvicorn
from amp_common.ids import DUMMY_CREDENTIAL
from amp_sandbox.backend import SandboxBackend
from amp_sandbox.container import ContainerBackend
from amp_sandbox.fake import FakeBackend

from amp_sandbox_service.agents import ConfigError
from amp_sandbox_service.app import create_app
from amp_sandbox_service.storage import FilesystemObjectStore

#: The fake backend's stand-in for the credential its key proxy would hold.
_FAKE_MODEL_CREDENTIAL = DUMMY_CREDENTIAL


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="amp-sandbox-service")
    parser.add_argument("--agents", type=Path, required=True, help="agent definition file")
    parser.add_argument("--store-dir", type=Path, required=True, help="run output directory")
    parser.add_argument("--backend", choices=["fake", "container"], default="fake")
    parser.add_argument("--worker-url", help="the container backend's Worker (--backend container)")
    parser.add_argument(
        "--worker-token-file",
        type=Path,
        help="file holding the token the Worker expects (--backend container)",
    )
    parser.add_argument("--wall-clock-limit", type=float, default=1800.0, help="seconds")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    backend: SandboxBackend
    if args.backend == "container":
        if not args.worker_url or args.worker_token_file is None:
            parser.error("--backend container needs --worker-url and --worker-token-file")
        backend = ContainerBackend(
            worker_url=args.worker_url,
            api_token=args.worker_token_file.read_text().strip(),
            wall_clock_limit_s=args.wall_clock_limit,
        )
    else:
        backend = FakeBackend(
            model_credential=_FAKE_MODEL_CREDENTIAL, wall_clock_limit_s=args.wall_clock_limit
        )
    try:
        app = create_app(
            agents_file=args.agents, backend=backend, store=FilesystemObjectStore(args.store_dir)
        )
    except ConfigError as error:
        parser.exit(2, f"amp-sandbox-service: {error}\n")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
