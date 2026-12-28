"""``amp-sandbox-service``: serve the sandbox service with uvicorn.

The agent definition file is the only source of agent definitions; in the cluster
it is the mounted ConfigMap. ``--backend fake`` (T1), ``--backend container`` (lite
mode: the Worker in ``workers/sandbox``, under ``wrangler dev`` locally) or ``--backend
microvm`` (full mode: agent-microbox in one Kubernetes Job per run, configured by the
mounted ``--microvm-config``; the service's own service-account token reaches the API
server). A microVM configuration that would run microbox as a guest agent UID stops the
service before it serves anything (exit 2), so the deployment fails.
"""

import argparse
import logging
import signal
import sys
from datetime import timedelta
from pathlib import Path

import uvicorn
from amp_common.ids import DUMMY_CREDENTIAL
from amp_sandbox.backend import BackendError, SandboxBackend
from amp_sandbox.container import ContainerBackend
from amp_sandbox.fake import FakeBackend
from amp_sandbox.handover import HandoverDirectory
from amp_sandbox.jobs import Jobs
from amp_sandbox.kubernetes import KubernetesApi, KubernetesError
from amp_sandbox.microvm import (
    MicroVMBackend,
    MicroVMConfig,
    MicroVMConfigError,
)
from amp_sandbox.package_pods import (
    PackagePodConfig,
    PackagePodConfigError,
    PackagePods,
    RunPackages,
)

from amp_sandbox_service.agents import ConfigError
from amp_sandbox_service.app import MAX_TIME_LIMIT_S, create_app
from amp_sandbox_service.run_log import PiiServiceRunLog
from amp_sandbox_service.storage import FilesystemObjectStore

_log = logging.getLogger(__name__)

#: The fake backend's stand-in for the credential its key proxy would hold.
_FAKE_MODEL_CREDENTIAL = DUMMY_CREDENTIAL
#: How long open requests may go on once the service is told to end. Kubernetes gives it 30
#: seconds, in which it also has to end its runs.
_OPEN_REQUESTS_S = 5


#: The longest time to keep large outputs, about a hundred years; 0 is for ever.
_MAX_KEEP_DAYS = 36_500


def _end(_signal: int, _frame: object) -> None:
    sys.exit(0)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="amp-sandbox-service")
    parser.add_argument("--agents", type=Path, required=True, help="agent definition file")
    parser.add_argument("--store-dir", type=Path, required=True, help="run output directory")
    parser.add_argument("--backend", choices=["fake", "container", "microvm"], default="fake")
    parser.add_argument("--worker-url", help="the container backend's Worker (--backend container)")
    parser.add_argument(
        "--worker-token-file",
        type=Path,
        help="file holding the token the Worker expects (--backend container)",
    )
    parser.add_argument(
        "--packages-config",
        type=Path,
        help="how the container backend starts the pods that download a repository's locked"
        " packages, TOML (--backend container); without it a run that needs some is an error",
    )
    parser.add_argument(
        "--microvm-config",
        type=Path,
        help="the microVM backend's configuration, TOML (--backend microvm)",
    )
    parser.add_argument(
        "--upstream-dir",
        type=Path,
        help="the files name and leaving: the key proxy's upstream (GET /v1/upstream)",
    )
    parser.add_argument(
        "--handover-dir",
        type=Path,
        help="the hand-over storage (--backend microvm and --packages-config: needed, the one the"
        " pods mount)."
        " Everything in it is deleted at start and stop",
    )
    parser.add_argument(
        "--pii-service",
        metavar="URL",
        help="where the run logs' entries about the model traffic come from; without it"
        " every log says that they are missing",
    )
    parser.add_argument(
        "--pii-token-file",
        type=Path,
        help="this service's token for the PII service, read again for every request",
    )
    parser.add_argument(
        "--amp-commit",
        default="",
        help="the commit of AMP this service was installed from, for each run's factory state"
        " (./setup names it; a suffix +changes says that the checkout had uncommitted changes)",
    )
    parser.add_argument(
        "--wall-clock-limit",
        type=float,
        default=1800.0,
        metavar="SECONDS",
        help="the time limit of a run that asks for none",
    )
    parser.add_argument(
        "--keep-outputs-days",
        type=int,
        default=90,
        metavar="DAYS",
        help="how old a run gets before its patch, its log and what its checks printed are"
        " deleted, for good; its other outputs stay. 0 keeps everything",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    if (args.pii_service is None) != (args.pii_token_file is None):
        parser.error("--pii-service and --pii-token-file go together")
    if not 1 <= args.wall_clock_limit <= MAX_TIME_LIMIT_S:
        parser.error(f"--wall-clock-limit must be from 1 to {MAX_TIME_LIMIT_S} seconds")
    if not 0 <= args.keep_outputs_days <= _MAX_KEEP_DAYS:
        parser.error(f"--keep-outputs-days must be from 0 (for ever) to {_MAX_KEEP_DAYS}")
    run_log = PiiServiceRunLog(args.pii_service, args.pii_token_file) if args.pii_service else None
    backend: SandboxBackend
    package_pods: PackagePods | None = None
    if args.backend == "container":
        if not args.worker_url or args.worker_token_file is None:
            parser.error("--backend container needs --worker-url and --worker-token-file")
        packages = None
        if args.packages_config is not None:
            if args.handover_dir is None:
                parser.error("--packages-config needs --handover-dir")
            try:
                pods = PackagePodConfig.from_toml(args.packages_config.read_text(encoding="utf-8"))
                api = KubernetesApi.in_cluster()
            except (OSError, PackagePodConfigError, KubernetesError) as error:
                parser.exit(2, f"amp-sandbox-service: package fetch: {error}\n")
            jobs = Jobs(api, namespace=pods.namespace, owner=pods.owner)
            package_pods = PackagePods(jobs, pods)
            packages = RunPackages(
                fetch=package_pods,
                handover=HandoverDirectory(args.handover_dir),
                max_bundle_bytes=ContainerBackend.max_bundle_bytes,
            )
        backend = ContainerBackend(
            worker_url=args.worker_url,
            api_token=args.worker_token_file.read_text().strip(),
            wall_clock_limit_s=args.wall_clock_limit,
            scratch=args.handover_dir,
            packages=packages,
        )
    elif args.backend == "microvm":
        if args.microvm_config is None or args.handover_dir is None:
            parser.error("--backend microvm needs --microvm-config and --handover-dir")
        try:
            config = MicroVMConfig.from_toml(args.microvm_config.read_text(encoding="utf-8"))
        except (OSError, MicroVMConfigError) as error:
            parser.exit(2, f"amp-sandbox-service: microVM backend: {error}\n")
        try:
            api = KubernetesApi.in_cluster()
        except (KubernetesError, OSError) as error:
            parser.exit(2, f"amp-sandbox-service: microVM backend: {error}\n")
        backend = MicroVMBackend(
            api=api,
            config=config,
            handover=HandoverDirectory(args.handover_dir),
            wall_clock_limit_s=args.wall_clock_limit,
        )
    else:
        backend = FakeBackend(
            model_credential=_FAKE_MODEL_CREDENTIAL, wall_clock_limit_s=args.wall_clock_limit
        )
    store = FilesystemObjectStore(args.store_dir)
    try:
        app = create_app(
            agents_file=args.agents,
            backend=backend,
            store=store,
            upstream_dir=args.upstream_dir,
            handover=args.handover_dir,
            run_log=run_log,
            amp_commit=args.amp_commit,
            keep_outputs=timedelta(days=args.keep_outputs_days) or None,
        )
    except ConfigError as error:
        parser.exit(2, f"amp-sandbox-service: {error}\n")
    # A service that waits still ends when it is told to: as process 1 of its container it
    # needs a handler for that. uvicorn puts its own in its place while it serves.
    signal.signal(signal.SIGTERM, _end)
    # The app destroys the sandboxes and repositories it finds when it starts: never those of
    # a service that still runs.
    store.wait_until_alone()
    if package_pods is not None:
        try:
            package_pods.clear()
        except BackendError as error:
            # They have no secret and a deadline of their own.
            _log.warning("the pods of an earlier service's package fetch may still run: %s", error)
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        timeout_graceful_shutdown=_OPEN_REQUESTS_S,
    )
