"""``amp-sandbox-service``: serve the sandbox service with uvicorn.

The agent definition file is the only source of agent definitions; in the cluster
it is the mounted ConfigMap. Only the fake backend exists so far; the microVM and
container backends join later behind the same ``--backend`` option.
"""

import argparse
from pathlib import Path

import uvicorn
from amp_common.ids import DUMMY_CREDENTIAL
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
    parser.add_argument("--backend", choices=["fake"], default="fake")
    parser.add_argument("--wall-clock-limit", type=float, default=1800.0, help="seconds")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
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
