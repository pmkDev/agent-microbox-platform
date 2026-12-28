# microVM backend (full mode)

Status: implemented, with its T2 green on a GitHub-hosted runner with KVM ([`t2-microvm-backend`](https://github.com/pmkDev/agent-microbox-platform/actions/runs/52354847098), 2026-12-28: `./setup --mode full` with scenarios (a), (b) and (d), 72 of 72 T2 tests, the NetworkPolicies, `./teardown`; evidence in [`docs/evidence/microvm-backend/`](evidence/microvm-backend/)). A run took 12 to 15 s there, box setup and the image pull included. A run with a toolchain and a short check took about 30 s, both boxes included. Spec: [Components](spec/amp.md#components), [seam 2](spec/amp.md#seams); [ADR-0003](adr/0003-two-sandbox-backends.md), [ADR-0004](adr/0004-kvm-pod-non-agent-uid.md), [ADR-0011](adr/0011-kvm-device-plugin-runtime-default-profiles.md), [ADR-0012](adr/0012-microvm-run-pods-fetch-their-image.md).

Each run is one Kubernetes Job in namespace `amp-runs` whose pod runs agent-microbox v0.3.0 (pinned and signed) with the forwarder. A run whose repository names [checks](repository-config.md#checks) gets a second Job after it, whose pod has no forwarder ([ADR-0019](adr/0019-checks-in-a-second-sandbox.md)). A run whose repository names [lockfiles](repository-config.md#lockfiles) gets one before it, which [downloads the packages](#the-package-fetch). The box is the boundary; everything here only sets it up and carries its outputs out.

## Pieces

| Piece | Where | What it does |
|---|---|---|
| `MicroVMBackend` | `packages/amp-sandbox` (`amp_sandbox.microvm`) | The `SandboxBackend` the sandbox service uses with `--backend microvm`. Builds the run's Job (`job_manifest`, the one place a run pod's security properties are set; a package fetch's pod has them in `amp_sandbox.package_pods`), speaks the Kubernetes API with Python's standard library (`amp_sandbox.kubernetes`), never holds the model credential. |
| `MicroVMConfig` | the same module; rendered by the amp-sandbox-service chart as ConfigMap `amp/amp-sandbox-service-microvm` | Images, the runner UID, each agent image's microbox image and guest agent UID, the KVM resource and group, the policy gate's canary. Refuses a runner UID that is root or any agent image's guest agent UID: the service then does not start, and the chart does not render (the deployment fails). |
| The runner | `amp_sandbox.microvm_runner`, command `amp-microvm-runner` | Runs in the run pod: `gate` (init container) and `run` (the `microbox` container), or `check` in the pod of a [check box](#the-check-box), or `fetch` in that of the [package fetch](#the-package-fetch). |
| Run image | `packages/amp-sandbox/Dockerfile.microvm-runner` | Python slim (the pin of AMP's other images), git, the microbox binary from `ghcr.io/pmkdev/microbox-cli:v0.3.0@sha256:ff7bb084…` (its keyless signature by agent-microbox's release workflow at `refs/tags/v0.3.0` is checked with cosign while the image is built), `msb` 0.8.4 with libkrunfw (`/opt/microsandbox`, SHA-256 pinned), cosign v3.1.7, built from its tagged source with Go 1.27.5 (the toolchain SHA-256 pinned, every module checked against the Go checksum database), because no cosign release is built with a Go that fixes the image scan's HIGH findings. UID 10001. |
| Forwarder | `crates/forwarder`, image `localhost/amp/forwarder` | The run pod's native sidecar; configuration ConfigMap `amp-runs/amp-forwarder` (chart `amp-microvm`). |
| Forwarder certificate | `./setup` (`deploy/microvm.sh`) | Secret `amp-runs/amp-forwarder-tls` (type `kubernetes.io/tls`, for `host.microsandbox.internal`) and ConfigMap `amp-runs/amp-forwarder-ca` (the CA certificate only). The CA's key is deleted right after signing. |
| KVM device plugin | chart `amp-kvm-device-plugin`, namespace `kube-system` | generic-device-plugin 0.2.0 by digest: `/dev/kvm` as the resource `devic.es/kvm` ([ADR-0011](adr/0011-kvm-device-plugin-runtime-default-profiles.md)). |
| NetworkPolicy `runs-package-fetch` | chart `amp-base`, because lite mode has it too | The package fetch's HTTPS to public addresses, and nothing else but DNS ([ADR-0020](adr/0020-package-fetch.md)). |
| NetworkPolicy `microvm-run-image-fetch` | chart `amp-microvm` | The run pods' HTTPS to public addresses for microbox's image pull and signature check ([ADR-0012](adr/0012-microvm-run-pods-fetch-their-image.md), accepted). |

## A run

1. **start.** The backend takes the bundle of the base commit that the caller handed over, or clones the workspace repository on its side (in the sandbox service's pod), checks the base commit (otherwise the start fails before anything exists) and makes one; at most 100 MiB. (A clone goes through the service's `/tmp`, which holds 64 MiB: [limits](limits.md#repository-hand-over-limits).) It puts the bundle into the sandbox's directory in the [hand-over storage](#the-hand-over-storage) and creates the Job (`mvm-<16 hex>`) and an immutable ConfigMap `<id>-input` owned by it, holding `run.json` (run id, base commit, task, microbox image and agent UID for the agent definition's image, the agent definition's profiles and model, the wall-clock limit, the highest limits a repository config can set). A failure deletes all of them.
2. **The pod.**
   - `gate` (init container): `amp-microvm-runner gate --canary <API server endpoint>` returns once three connections in a row to the canary fail, i.e. once the pod's NetworkPolicy is enforced; after 120 s without that the pod fails. Nothing else of the run starts before it.
   - `forwarder` (native sidecar, UID 65532): `--run-id <run id>`, `--recorder-dir` (an emptyDir of its own, where it keeps who registered as the process recorder, so that a restart does not end the run), TLS on `127.0.0.1:8443` with the certificate above, the projected service-account token (audience `amp-pii-service`, one hour) as its identity for the PII service. Only it mounts the token and the key.
   - `microbox` (UID 10001, `devic.es/kvm: 1`, the forwarder's CA at `/var/run/amp/forwarder/ca.pem`, the path microbox's `amp-forwarder` profile names): `amp-microvm-runner run` refuses to go on as root or as the agent image's guest agent UID, links `msb` into the microsandbox home on the work volume (an emptyDir at `/amp/w`, below a directory only UID 10001 enters: msb refuses a world-writable, non-sticky ancestor of its home otherwise; `MSB_HOME=/amp/w/msb`, short, because msb derives Unix socket paths from it), checks the bundle out at the base commit (git checks its objects, a commit that would unpack to more than 1 GiB or 200,000 files and directories is refused before a file is written, and git has 240 seconds for all of it), reads the [repository config](#the-repository-config) from that commit, waits for the forwarder with a TLS handshake verified for `host.microsandbox.internal` against the forwarder's CA (so a wrong certificate stops the run before microbox), and runs
     `microbox run --task <task> --profile <profiles> --toolchain <name>@<version> --base <base commit> --image <microbox image> --events-dir <work>/out --state-dir <work>/state --json`.
     The task runs as `ANTHROPIC_API_KEY=dummy-secret-0000 ANTHROPIC_BASE_URL=https://host.microsandbox.internal:8443 exec /bin/sh -c <task>`: the agent's model API is the forwarder, through microbox's host service. An agent definition's `model` is set in front of it the same way ([sandbox service](sandbox-service.md#sandbox-service)).
     microbox starts a recorder of the box's processes, which registers at the forwarder before the agent runs ([forwarder](../crates/forwarder/README.md#behaviour)). What it reports is in the [run log](run-interface.md#programs-and-their-tool-calls).
     microbox ends a run whose command prints nothing for its idle limit (5 minutes by default), and an agent can work longer than that without a word. So a small shell loop runs beside the task and prints a dot, at most every 20 seconds, when a process of the agent user has started, ended or used CPU time since the last look (`agent_command`). microbox discards the dot like all output. An agent that does nothing still runs into the limit ([limits](limits.md#run-log-limits)).
   - Every security property is in `job_manifest`: restricted Pod Security, `RuntimeDefault` seccomp and AppArmor, no service-account token mounted but the forwarder's projected one, the run label `app.kubernetes.io/component: run` (amp-base: DNS and the PII service) and `app.kubernetes.io/name: amp-microvm-run` (the image egress).
3. **exec.** The backend polls the pod until the `microbox` container ended, then reads the runner's one result line (`AMP-MICROVM-RESULT <base64 JSON>`) from that container's log, and the forwarder's log. A pod no node can schedule for a minute (no `devic.es/kvm`, i.e. no KVM) fails the run; so does the Job's deadline (setup allowance 900 s + the wall-clock limit + 120 s).
4. **collect.** The patch (microbox's validated `<run_id>.patch`, only after a successful run), the event file and the run summary from microbox's `run_finished`, and the run's PII counts: the PII service tells the forwarder how many PII values it detected in each model request (`x-amp-pii-detections`, which the forwarder removes before the answer reaches the box) and the forwarder logs it (`pii_detections`); the backend sums those lines into model requests and detections. A run without a model request the PII service scanned has none. The sandbox service stores them in the run's metadata, and the exporter makes them the run's PII detection rate (a drift signal).
5. **stop**, only when the run is [stopped](run-interface.md#stopping-a-run). Puts an empty file `stop` next to the bundle in the hand-over storage, which the runner sees through the pod's read-only mount: that needs no way into the pod and no right the service does not have. The runner looks for it every second, ends the box as at the [wall-clock limit](#wall-clock-limit), and reports the run as `internal_error` with the records microbox had written. A pod whose runner has not started is destroyed instead, and so is one that has not ended after 30 seconds.
6. **destroy.** Deletes the Job, its pods and the input ConfigMap and waits until none is listed: the pod's end ends every process of the box and removes its volumes. Then it deletes the sandbox's directory in the hand-over storage. Idempotent, and safe during exec (exec then raises `SandboxGoneError`).

### The repository config

The runner reads `.amp.toml` ([repository config](repository-config.md)) from the objects of the start commit, before microbox or the box exists. One that is refused ends the run as `policy_rejected`. So does a `.microbox.toml` there that names anything but `[limits]` and `[toolchains]`, above all hooks and hosts, or that the runner cannot read (`read_microbox_policy`; [why](adr/0018-repository-config.md#amendment-2026-12-25-a-repository-has-no-hooks-and-opens-no-hosts)).

- **Toolchains** become `--toolchain` options. microbox looks each one up among the bundles pinned in its release, fetches it with cosign, checks its signature and digest and copies it into the box. A version it does not have is `toolchain_rejected`, with its list of those it has.
- **Limits** have no option in microbox v0.3.0; it reads them from the project policy of its base commit. So the runner makes a commit of the start commit's files with `[limits]` added to `.microbox.toml`, in the pod's checkout only, and passes that as `--base`. In the events `project_policy` still names the start commit, and the derived one as `microbox_commit`. The patch counts only when it applies to the start commit; otherwise, because the agent changed `.microbox.toml` at or next to the added lines, the run is `patch_rejected`.
- **The run pod's size** bounds the limits of `.amp.toml`, which the runner checks (it does not check `[limits]` in a repository's own `.microbox.toml`): the box gets at most the `microbox` container's memory limit less 2 GiB and the work volume's size less 9 GiB, by default 8 GiB and 17 GiB. The limits are Kubernetes limits, not requests: a run without a config takes no more than before.

### The package fetch

When the start commit's `.amp.toml` names [lockfiles](repository-config.md#lockfiles), the backend fetches their packages before the run has a sandbox ([ADR-0020](adr/0020-package-fetch.md)).

1. The service reads the config and the lockfiles from git's objects, without unpacking a file, and puts them into `pkg-<16 hex>/lockfiles` in the hand-over storage, next to an empty `pkg-<16 hex>/packages`. A config that is refused is left to the runner, whose run then has its events, and so is a commit that git needs more than 64 MiB in one piece for: without lockfiles it runs as ever ([limits](limits.md#package-limits)).
2. A Job of the same name runs `amp-microvm-runner fetch` (`amp_sandbox.package_fetch`) behind the policy gate. The pod mounts those two directories and nothing else: no source, no task, no token, no `/dev/kvm`. It works out from the lockfiles which files a box needs (`amp_sandbox.lockfiles`), downloads them, and keeps each under the name of its hash, if it has the lockfile's. It prints one result line, and the Job is deleted.
3. The `microbox` container of the agent's box and of the check box mounts `pkg-<16 hex>/packages` read-only. The runner reads the start commit's lockfiles again, copies the files they name into a folder of its own, checks each copy, adds AMP's scripts (`amp_sandbox/box/`), and passes the folder with `--packages` (`amp_sandbox.package_folder`).
4. In the box, `install.sh` installs them offline as the agent's user, before the task or the checks start: for at most 15 minutes before the task, and before the checks for as long as they have together. That time is part of the box's [time limit](#wall-clock-limit), so a shorter one ends the run first (`limit_reached`). The task's environment, with the dummy key and the model's address, does not exist yet then. The box's programs `npm`, `npx`, `cargo` and `pip` are AMP's wrappers: they start the real one, and explain a failure that comes from a missing package.
5. A package that cannot be installed, `amp-need-package`, and a task that failed for a missing package leave a file as the box's only patch. The runner turns it into `packages_rejected` with the message, and the run has no patch.

The directory is deleted when the run has ended. A fetch may take 10 minutes, and its Job 15 with the pod's start; the run's time limit begins after it. `amp stop` and `amp kill` delete its Job, pod and directory at once: it has no events to wait for. The run is then `stopped` or `killed`. During the installation a stop ends the box as at any other time.

### The check box

When the agent has made a patch and the start commit names [checks](repository-config.md#checks), the service starts a second sandbox with that patch ([ADR-0019](adr/0019-checks-in-a-second-sandbox.md)): another Job, after the first one is gone, with the same steps and these differences.

- **The pod** has the `gate` and `microbox` only: no forwarder, no projected token, no certificate, the namespace's default service account, and the label `app.kubernetes.io/component: check` instead of `run`, so the PII service is closed to it. The patch lies next to the bundle in the hand-over storage.
- **`amp-microvm-runner check`** (`amp_sandbox.check_runner`) reads the config from the start commit as above, applies the patch, and makes the commit that microbox gets: the patched files, a directory `.amp-checks-<random>` with the commands, and a `.microbox.toml` with nothing but the box's size. Toolchains that the start commit's own `.microbox.toml` names are passed on, and its limits for CPU, memory and disk apply; its other limits do not.
- **The box** runs with `--profile offline`. In it, a shell script takes AMP's directory out of the workspace, puts the agent's `.microbox.toml` back, and runs the checks one after the other. It keeps the last 512 KiB of what they print, shared evenly between them. At the end it puts the workspace back as it was and writes the report into the directory: the box's patch.
- **Its time** is the run's time limit once more. The checks get what is left of it when microbox starts, less three minutes (at most half) for the box itself. A dot a minute keeps microbox from ending a box as idle whose check prints nothing, because that would lose every result.

### The hand-over storage

A run's workspace gets from the sandbox service into the run pod through one directory of the node, `/var/lib/amp-handover`, which `./setup` creates and `./teardown` removes ([`deploy/microvm.sh`](../deploy/microvm.sh)). The chart claims it twice, because a claim cannot be used from another namespace: `amp/amp-sandbox-service-handover`, where the service writes, and `amp-runs/amp-handover` ([`handover.yaml`](../deploy/charts/amp-sandbox-service/templates/handover.yaml)).

- **One run cannot read another's.** A run pod mounts only the directory named after its own sandbox (`subPath`), and the one with its own run's packages, both read-only, and only in its `microbox` container. The pod of a package fetch can write into the packages' directory of its own run and no other. The name comes from the service, and the agent has no say in the pod.
- **The box never sees it.** The runner checks the commit out into the pod's own work volume and gives microbox that directory; microbox copies it into the box. Nothing of the storage is mounted there.
- **On the node** the directory belongs to the service's UID (65532) and the run pods' group (10001), mode 2750: no other user of the machine reads it, but root does.
- **It is emptied** with each run, on every way the run can end, and by the next start of the service after a crash ([sandbox service](sandbox-service.md#sandbox-service)).

k3s's own storage class, local-path, does not fit: it gives every claim a directory of its own and cannot share one between namespaces. The service has no right to create volumes, and a run pod no way to reach the service, so neither a volume per run nor a download is possible without widening a permission ([ADR-0011](adr/0011-kvm-device-plugin-runtime-default-profiles.md#amendment-2026-12-24-one-claim-for-the-hand-over-storage)).

### Event file

microbox's own, with these changes, for which `schema_version` stays 1:

- Every record's `run_id` is AMP's run id (the sandbox service names runs, and the exporter files a run under it), and microbox's id moves to `microbox_run_id`.
- `run_started` has `start_commit`, the commit the runner checked out for the box. The run's [factory state](run-interface.md#factory-state) takes it from there.
- Where the runner made a commit with limits for microbox, `project_policy` names the start commit as `commit` and the made one as `microbox_commit` ([above](#the-repository-config)).

When the runner ends a run itself (its UID guard, a failed checkout, no forwarder, the wall-clock limit), it writes the records microbox would have written, `limit_reached` and `run_finished`, with `"recorded_by": "amp-microvm-runner"`.

### Wall-clock limit

The run's time limit (its `time_limit_seconds`, otherwise the sandbox service's `--wall-clock-limit`) bounds each of its two sandboxes, box setup (image pull, signature check, boot, copy-in) and the installation of the packages included. The [package fetch](#the-package-fetch) before them has limits of its own. When it is reached, the runner kills microbox and its box, waits until their processes are gone (at most 10 seconds) and runs `microbox stop --all`, which destroys the box at once (INV-41), then records `limit_reached` (`limit: wall_clock`) and `run_finished` (`limit_reached`, exit 5, no patch). microbox's own limits (its profiles' and the workspace's `.microbox.toml`) still apply inside; the first that is reached ends the run.

One of them is a wall clock of 30 minutes, which microbox can only be given another value for in the project policy. So for a longer time limit the runner adds `[limits.wall_clock]` with it to the `.microbox.toml` of the commit microbox gets, as for [`[limits]`](#the-repository-config), for the agent's box and for the check box. Microbox's clock starts later than the runner's, so the runner's always ends the run. A `wall_clock` that the repository's `.microbox.toml` has already stays as it is for the agent's box, and a shorter one ends the run earlier.

## Configuration

```sh
amp-sandbox-service --backend microvm --microvm-config /etc/amp-microvm/microvm.toml ...
```

The chart renders the file from its values (`deploy/charts/amp-sandbox-service/values.yaml`, `microvm:`). Every key but `images` has a default except the five below; unknown keys are errors.

```toml
namespace = "amp-runs"
runner_image = "localhost/amp/microvm-runner:src-…"
forwarder_image = "localhost/amp/forwarder:src-…"
runner_uid = 10001                  # never root, never a guest agent UID
policy_canary = "10.0.0.4:6443"     # the API server endpoint (./setup)
kvm_group = 993                     # the GID owning /dev/kvm on the host; 0: none
handover_claim = "amp-handover"     # the hand-over storage in the run namespace (the default)

[images.scripted]                   # agent definition image -> microbox --image, guest agent UID
microbox_image = "microbox-base"
agent_uid = 1000

[images.microbox-claude]
microbox_image = "microbox-claude"
agent_uid = 1000
```

The agent UID is the `agent` user of the image in the pinned agent-microbox release (`images/base/Dockerfile`, `AGENT_UID`). The T2 test `test_microbox_runs_as_a_uid_other_than_the_guest_agent_uid` measures it in a real box and fails if the configuration disagrees, so the check compares the right numbers when a release changes it.

The sandbox service gets its own service account `amp/amp-sandbox-service` with a Role in `amp-runs` only: Jobs (create, get, list, delete), ConfigMaps (create, delete), pods (get, list, deletecollection) and `pods/log` (get). Its NetworkPolicy allows the API server and the PII service (for [run logs](adr/0017-run-log-from-the-model-traffic.md)), nothing else.

## Running it

```sh
./setup --non-interactive --mode full                     # KVM, k3s, the device plugin, the platform, scenarios (a), (b), (d)
KUBECONFIG=~/.local/state/amp/kubeconfig AMP_KUBECTL="k3s kubectl" \
  uv run --locked pytest packages/amp-sandbox/tests/t2_microvm_backend.py   # T2
KUBECTL="k3s kubectl" deploy/check-network-policies.sh    # the run pods' network, probed
./teardown --non-interactive
```

The T2 module drives the backend from the host through `kubectl proxy`, with the deployed configuration under an owner label of its own, so it never touches the sandbox service's runs. Without `/dev/kvm`, without a node offering `devic.es/kvm` or without the platform every test fails; none is skipped. CI splits it into [three parts](setup.md#t2-in-ci) that run at once.

### What the tests prove

| Test | Layer | Proves |
|---|---|---|
| `test_microvm_config.py` | T1 | the run pod meets restricted Pod Security; microbox runs as the runner UID and no container as root or an agent UID; only `microbox` gets `devic.es/kvm`; only the forwarder holds the audience-bound token and the TLS key; the gate comes first; the pod of a check box has no forwarder, token or CA; that of the package fetch has the lockfiles only, no credential and no KVM; microbox gets the CA and only the CA; a configuration with microbox's UID equal to an agent UID is refused (`test_microbox_must_not_run_as_the_guest_agent_uid`) |
| `test_microvm_runner.py` | T1, a stand-in microbox | the repository config: its toolchains on microbox's command line, its limits in the policy of the commit microbox gets, one that is refused starts no microbox, nor does a `.microbox.toml` with hooks, hosts, profiles or secrets, however TOML lets them be spelled, or one that only microbox could read; a patch that does not apply to the start commit is refused; the agent definition's model in the agent's environment; the runner's UID guard (`test_microbox_never_runs_under_the_guest_agent_uid`, and root); the forwarder check is one TLS handshake against its CA, and a certificate from another CA stops the run; the microbox command line; the run id relabelling; a failed agent keeps no patch; the wall-clock limit stops the box and is recorded, and so does a stop, with the events there are; a time limit above microbox's 30 minutes is in the policy it gets; no forwarder or no base commit, no microbox; the gate waits and fails; the dots of an agent that works, and none of one that does not |
| `test_check_runner.py` | T1, a stand-in microbox that runs the script | a check box's runner: the profile is `offline` whatever the agent's are; the commands, size and toolchains are the start commit's although the patch changes them; no host or hook of a `.microbox.toml` is in the commit microbox gets; what a check leaves in the workspace does not cost the results; a check that takes too long keeps its output; the box has more than 30 minutes when the run does |
| `test_lockfiles.py` | T1 | which files the three lockfiles mean for a box, also AMP's own; another registry, a git, path or URL source, a missing or weak hash, a name or URL that leads elsewhere, and a file that is not what it says are refused with the package's name |
| `test_package_fetch.py` | T1, a registry on this machine | only a file with the lockfile's hash is kept; no redirect, no other host, no private address, also when the name's answer changes, no other certificate, no proxy or credential of the environment; the limits for size and time, also with a registry that trickles |
| `test_package_folder.py`, `test_microvm_packages.py` | T1, a stand-in microbox that runs the task | a fetched file that changed, or is missing, starts no box; the task and the checks have the packages and the patch has not; what ends a run because of a package is its message |
| `TestFakeBackendPackages` (the packages contract) | T1, the real pip, npm and cargo, a registry on this machine | the cases of `TestPackages` below, without a VM |
| `test_checks.py` | T1 | a report is untrusted: a line that is not proper is no result; every check has a result, whatever becomes of its box |
| `test_microvm_backend.py` | T1, an in-memory API server | the backend's calls: the Job and its immutable input ConfigMap owned by it, the bundle in the hand-over storage and its removal, the result read from the log, a failed input leaves no Job, a missing base commit makes no call, no node with `devic.es/kvm` fails the run instead of waiting, a gate failure is named, a stop is a file next to the bundle and reaches only its own run, destroy during exec, `live` per owner |
| `test_service.py::test_the_service_does_not_start_when_microbox_would_run_as_the_agent_uid` | T1 | the sandbox service exits 2 on such a configuration, so its pod never serves and `helmfile apply` fails |
| `test_microvm_charts.py` | T1, the pinned helm | the rendered configuration loads; the chart refuses to render with microbox's UID equal to an agent UID (`test_the_deployment_fails_when_microbox_runs_as_the_guest_agent_uid`); a microVM run pod reaches the PII service and public HTTPS only; the sandbox service reaches the API server and the PII service only; a check box's pod public HTTPS only; the package fetch public HTTPS only, no pod of any chart and no private range; its Role; only the device plugin is privileged, outside AMP's namespaces |
| `crates/forwarder/tests/tls.rs::alpn_negotiates_http_1_1_and_every_handshake_logs_its_protocol` | T1 | the forwarder picks HTTP/1.1 for a client that prefers h2, refuses an h2-only client, and logs each handshake's protocol (`tls_established`) |
| `TestRepositoryConfig` | T2 | Python, Node and Rust in one box, each in the version the config names and each running a program, Rust compiling one; the box itself has the CPUs, memory and disk the config raises, after the agent rewrote the file; the definition's model is the only one in the agent's environment |
| `TestPackages` (the packages contract) | T2, the public registries | a project with Python, Node and Rust packages is worked on and checked offline; an install script that calls out does it only in the box, as a denial event, and its package is named; a wrong hash ends the run before its box, for each of the three; stopping a run deletes the fetch's Job, pod and directory; a run that is stopped or reaches its time limit during the installation ends as such; a run ends with the package, version and reason when the agent needs another one, and when `pip`, `npm` or `cargo` fails for one |
| `TestMicroVMBackend` (the contract suite with the repository config's cases) | T2 | the agent works with exactly the Python version the config names; a version that is not offered lists those that are; unknown and reserved keys and a raised limit without a reason start no agent; an agent that changes the config changes nothing about its run; a forbidden host is blocked and is a denial event; the agent sees only the dummy key; the patch applies to the base commit; the event file comes back; the run pod is gone after success, failure, the limit, an exception, a failed start and a destroy during exec; a run's own time limit holds; stopping one run ends its pod, or its check box's, keeps its events and leaves another run alone |
| `TestRunPod::test_microbox_runs_as_a_uid_other_than_the_guest_agent_uid` | T2 | the agent's UID measured in the box equals the configured one and differs from microbox's |
| `TestRunPod::test_the_model_path_goes_through_the_forwarder_over_http_1_1` | T2 | the agent reaches the mock model through the forwarder, PII service and key proxy; the runtime's TLS connection to the forwarder negotiates HTTP/1.1 or offers no ALPN (observed in CI on 2026-12-20: msb 0.8.4 offers none, and the forwarder speaks HTTP/1.1), and no handshake fails; `api.anthropic.com` is a denial |
| `TestRunPod::test_the_agent_starts_only_after_the_pods_network_policy_is_enforced` | T2 | the gate ended successfully before `microbox` started |
| `TestRunPod::test_libkrun_runs_under_the_runtime_default_seccomp_and_apparmor_profiles` | T2 | the box ran with `RuntimeDefault` seccomp and AppArmor; the runner's process has a seccomp filter and an AppArmor label |
| `TestScenarios` | T2 | scenarios (a), (b) and (d) pass the CLI's own checks against the microVM backend, and the exporter counts their runs and denials without a parse error |
| `TestRefusedPolicy` | T2 | through the deployed service, handed over without the check of `amp run --repository`: a repository whose start commit names `[hooks]` or `egress.allow` in `.microbox.toml` ends as `policy_rejected` (exit 4), and its only event is the runner's: microbox, which runs the hooks and starts the box, did not start |
| `TestTimeLimitAndStop` | T2 | with a time limit of 60 minutes, microbox's own limit in the events is 60 minutes too, for the agent's box and for the check box; `amp stop` through the deployed service leaves no Job, no pod and nothing in the hand-over storage; the run's events are there, and its log with the programs that ran, which says that the recording was cut off |
| `TestHandedOverRepository` | T2 | through the deployed service with `amp run --repository`: AMP's own repository arrives whole, and neither the bundle nor the storage is in the box; a repository just below 100 MiB runs, one above is refused; the storage is empty after every run, and after the service was killed with SIGKILL during one, whose Job is gone too |
| `TestRunLog` | T2 | through the deployed service: `amp follow` shows a run's tool calls and results while it still runs, from the start; a printed tool call is none in the log; a script that a tool call started stands below it with the programs it started, their parents and exit codes, and the agent can neither report a program itself nor register as the process recorder; an agent that works for longer than its idle limit without printing is not stopped; Claude Code started as `claude-judging` or `claude-implementing` asks for that definition's model and no other, as the factory state and the log show |
| `TestChecks` | T2 | through the deployed service, with an agent whose own box has the model: a repaired repository passes its checks (exit 0) and one that is not fails them (exit 20); the check box has no key, no model and no host; an agent that rewrites `[checks]` and opens a host and a hook in `.microbox.toml` changes none of that |
| `./setup --mode full` smoke test | T2 | scenarios (a), (b) and (d) through the sandbox service (`docs/evidence/setup/smoke-<scenario>.json`) |
| `deploy/check-network-policies.sh` (`probe-microvm-run-pod`, `probe-check-pod`, `probe-package-fetch`) | T2 | the NetworkPolicies of a run's pod, of its check box's and of the package fetch's in a real cluster |
