# Container backend (lite mode)

Status: runs under local `wrangler dev` with Docker (T2) and in `./setup --mode lite`, where its sandboxes' model calls pass the PII service and the key proxy like every other model call (#27); the [live demo](live-demo.md) deploys the same Worker code to Cloudflare from CI (#22). Spec: [Components](spec/amp.md#components), [seam 2](spec/amp.md#seams), user stories 47 and 48; [ADR-0003](adr/0003-two-sandbox-backends.md), [ADR-0009](adr/0009-typescript-for-the-container-backend-worker.md), [ADR-0014](adr/0014-lite-mode-worker-calls-the-pii-service.md).

**Containers isolate less than microVMs.** Lite mode shares the host kernel with every sandbox, and locally its network isolation rests on a host firewall that `./setup` installs for `wrangler dev`'s gaps: see [limits](limits.md#lite-mode-limits).

## Pieces

| Piece | Where | What it does |
|---|---|---|
| `ContainerBackend` | `packages/amp-sandbox` (`amp_sandbox.container`) | The `SandboxBackend` the sandbox service uses with `--backend container`. Speaks the Worker's HTTP API with Python's standard library; holds only the Worker's API token, never the Worker's token for the PII service or a model credential. |
| The Worker | `workers/sandbox` (TypeScript) | One `RunSandbox` Durable Object per run, which starts the run's container with Sandbox SDK 1.0's Container API and `enableInternet: false`, installs the outbound handlers, runs the task and collects the outputs. A `Registry` object lists the sandboxes. |
| Host firewall | `deploy/lite-firewall.sh` | `iptables` rules (comment `amp-lite`) for Docker's default bridge, where `wrangler dev` puts every sandbox: no new connection to this machine except workerd's egress listeners on the gateway address, none to private, link-local or CGNAT addresses, no UDP but DNS; and from outside this machine no new connection to the egress sidecars' control port (39001), whether forwarded to the bridge or relayed by Docker's userland proxy (which takes closing Docker's random published-port range to everything but loopback and the bridge). `./setup --mode lite` installs them before the Worker starts; T2 requires them. |
| Sidecar guard | `deploy/lite-sidecar-guard.sh` | Starts `wrangler dev` and stays next to it: puts `iptables` rules into each egress sidecar's network namespace, which the sandbox shares, so that the agent reaches neither the sidecar's control port nor another sandbox's egress port ([ADR-0016](adr/0016-seal-each-sandbox-inside-its-sidecars-namespace.md)). It writes to `wrangler dev`'s log which sidecar it sealed, and why not another; `deploy/lite-guard-log.sh` prints that, and `./setup` and the T2 checks do so when they fail. |
| Docker program | `deploy/lite-docker.sh` | What the guard gives `wrangler dev` as `docker`. On WSL2 (also macOS and rootless Docker) wrangler would start every sandbox with `SYS_ADMIN`, `/dev/fuse` and AppArmor `unconfined`; it does so only after Docker told it its security options, and this program does not pass that one question on. A sandbox so has Docker's default privileges everywhere. |
| Sandbox image | `workers/sandbox/container/Dockerfile` | `buildpack-deps:trixie-scm` pinned by digest (sh, git, curl, python3, ca-certificates; no Debian package installed at build), the agent user (UID 10001), two root-only helpers, `amp-sandbox-prepare` and `amp-sandbox-diff`, and [Claude Code](#claude-code). wrangler builds it from the Dockerfile, with Claude Code only for local lite mode (build argument `AGENT=claude`). The live demo's image has none, nor has the one that [`images.yml`](../.github/workflows/images.yml) scans with Grype and publishes from `main` as `ghcr.io/pmkdev/amp-sandbox-image` ([published images](setup.md#published-images)). |

## A run

1. **start.** `ContainerBackend` takes the bundle of the base commit that the caller handed over, or clones the workspace repository on its side, checks that the base commit exists (otherwise the start fails before any sandbox exists) and makes one; at most 32 MiB. It sends the bundle, which holds that commit without its history, with the run id, task and agent definition. The Worker creates a sandbox id (`ctr-<32 hex>`), registers it, starts the container, installs the outbound handlers (below) and runs `amp-sandbox-prepare` as root: it waits until the sidecar guard has sealed the sandbox (the sidecar's control port refuses connections; after 30 seconds the start fails), trusts the Cloudflare CA (`update-ca-certificates`, through a link to `/etc/cloudflare/certs/cloudflare-containers-ca.crt`), and checks the base commit out into `/workspace` (git checks the bundle's objects, a commit that would unpack to more than 1 GiB or 200,000 files and directories is refused before a file is written, and git has 240 seconds for all of it) with git's data in `/opt/amp` (root only), as agent-microbox keeps its baseline. A commit with an `.amp.toml` is refused before that: lite mode has no toolchains and no limits to set yet ([repository config](repository-config.md#lite-mode)). A failure destroys the container and answers 422.
2. **exec.** The task runs as `/bin/sh -c <task>` as the agent user in `/workspace`, with only `HOME`, `PATH`, `LANG`, `ANTHROPIC_API_KEY=dummy-secret-0000`, `ANTHROPIC_BASE_URL=https://api.anthropic.com`, `NODE_EXTRA_CA_CERTS` and, when the agent definition names a `model`, that model under each name by which Claude Code asks for one, as in full mode. At the wall-clock limit, or when the run is [stopped](run-interface.md#stopping-a-run), it is killed; then every process of the agent user is killed, so nothing changes the workspace or reaches a handler after the run.
3. **collect.** After an exit 0, `amp-sandbox-diff` (root, no hooks, no external diff or text conversion) gives `git diff --binary` against the base commit, without the new files that git ignores, as in full mode. A patch that breaks one of [agent-microbox's patch rules](https://github.com/pmkDev/agent-microbox/blob/v0.2.0/docs/configuration.md#patch-rules) is not kept, and the run ends as `patch_rejected`, as in full mode; the Worker reads the patch itself for that, with a parser as strict as agent-microbox's (`src/patch.ts`), and takes no more of it than the limit. A submodule's own git configuration, which is the agent's, is never read. The event file is the run's records in agent-microbox's event schema (`schema_version` 1): `run_started`, the handlers' `denial` and `egress_allowed`, `limit_reached`, `run_finished`; the summary has microbox's status names and exit codes. The exporter's parser reads both (T2 test).
4. **destroy.** Stops the container and deletes the run's state; idempotent, and safe during exec (exec then answers 410, which `ContainerBackend` raises as `SandboxGoneError`).

## Claude Code

The agent definitions `claude-code`, `claude-judging` and `claude-implementing` run the real Claude Code in the container, each with its own model. Its version is pinned in the Dockerfile, on its own: the one in full mode comes with agent-microbox's release, so the two can differ for a while. Docker fetches it by a checksum that is raised by hand, so Renovate's pull request for a new version stays red until then. `/etc/claude-code/managed-settings.json` is root's and says what microbox-claude's says: no permission prompts, no sandbox of its own (the container is the boundary, [weaker than a microVM](limits.md#lite-mode-limits)), no self-update and no traffic but the model's. The image with Claude Code is built on your machine and never published; so AMP's image scan does not cover it either.

```sh
uv run --locked amp run coding-task --agent claude-code   # needs real Claude: docs/real-claude.md
```

It sees `dummy-secret-0000` only; the key proxy holds the credential, outside every container. The [run log](run-interface.md#the-run-log) has every tool call, as in full mode, and can be followed while the run goes on. It has no process starts and ends with a `gap` that says so: a container shares this machine's kernel, so there is no kernel of its own whose audit subsystem a recorder could read.

## Egress

`enableInternet: false`: only HTTP on port 80 and HTTPS on port 443 leave a container, and only through the Worker's outbound handlers, installed before the agent's first command:

| Handler | Installed for | Does |
|---|---|---|
| `ModelOutbound` | HTTPS to `MODEL_HOST` (`api.anthropic.com`): the one allowed host | A run's forwarder's role ([ADR-0014](adr/0014-lite-mode-worker-calls-the-pii-service.md)): refuses plain HTTP, every method but POST and every path but `/v1/messages` and `/v1/messages/count_tokens`, and every call once the run is over; drops `authorization`, `x-api-key`, `proxy-authorization`, cookies and the session headers (`x-run-id`, `x-amp-session`, `x-amp-visitor`); sets `x-run-id` to the run's id and `authorization` to `Bearer <PII_SERVICE_TOKEN>`; forwards to `MODEL_UPSTREAM`, the PII service, which pseudonymizes the call and passes it to the key proxy and its upstream (the mock model, or Ollama), as in full mode. Refuses every call when either is unset. Takes the PII service's detection count (`x-amp-pii-detections`) off the answer, so the sandbox never sees it, and adds it to the run's PII counts, which come back with the outputs (`pii`) and give lite runs a PII detection rate. Records `egress_allowed`. The live demo replaces it with its own handler, which plays the key proxy's role with the demo's key (`src/demo/index.ts`). |
| `DeniedOutbound` | HTTPS to every other name (`*`), HTTP on port 80 to every destination | Records a `denial` (`kind` `dns` for a name, `tcp` for an address; `destination`, `port`, `protocol`) and fails the request: a handler can only answer with an HTTP response, and a client takes a 403 for a completed request, so the answer is cut short after its reason and the transfer fails (curl exits 18). |

Every name resolves to the interceptor's address, never to its real one, also when a public resolver is asked directly. HTTPS to an address literal carries no server name and is closed without reaching a handler: blocked, but without a denial event. Other ports and protocols have no handler. Locally, the sidecar lets traffic to Docker's bridge subnet and UDP other than DNS pass; the host firewall drops both, and the sidecar guard's rules refuse the bridge's subnet but for the sandbox's own egress port ([limits](limits.md#lite-mode-limits)).

## The Worker's HTTP API

Every request but `GET /healthz` needs `Authorization: Bearer <API_TOKEN>`. Bodies are JSON with exactly the fields listed.

| Request | Answer |
|---|---|
| `POST /v1/sandboxes` `{run_id, base_commit, task, agent: {name, image, profiles, model}, workspace_bundle}` (`model` can be null) | 201 `{sandbox}`; 400 for a bad body, 413 for a bundle over 32 MiB, 422 when the agent image has no container image (`AGENT_IMAGES`) or the workspace cannot be prepared, with `error` `repository_config` when the base commit has a [repository config](repository-config.md#lite-mode) |
| `POST /v1/sandboxes/<id>/exec` `{wall_clock_limit_ms}` (1 ms to 60 min) | 200 `{exit_code, limit_reached}`, also when the task was stopped; 409 when the task already ran; 410 when the sandbox is gone |
| `POST /v1/sandboxes/<id>/stop` | 204, also when the task has ended; 409 before exec; 410 when the sandbox is gone |
| `GET /v1/sandboxes/<id>/outputs` | 200 `{patch (base64), events (JSONL), summary}`, and `pii: {model_requests, detections}` once the PII service scanned a model request of the run; 409 before exec; 410 when gone |
| `DELETE /v1/sandboxes/<id>` | 204, also for an unknown id |
| `GET /v1/sandboxes` | 200 `{sandboxes: [...]}`: the ones whose container runs |

Configuration (`wrangler.jsonc` vars): `MODEL_HOST`, `MODEL_UPSTREAM` (empty in the file, so a Worker started without it refuses model calls; `./setup` passes the PII service's ClusterIP URL with `--var`), `AGENT_IMAGES` (agent definition image → container image; `microbox-claude` and `scripted` run in the sandbox image), optionally `SANDBOX_INSTANCE` (the containers' instance type; the live demo sets `lite`). Secrets, locally: `API_TOKEN` and `PII_SERVICE_TOKEN`, which `./setup` generates and keeps in Secrets `amp/amp-sandbox-worker-token` and `amp/amp-pii-worker-token`, passed to `wrangler dev` in an env file of mode 0600 (`--env-file`), never on its command line ([`deploy/lite.sh`](../deploy/lite.sh)). In the live demo: `API_TOKEN` and `MODEL_CREDENTIAL`, Cloudflare secrets.

## Running it

```sh
(cd workers/sandbox && npm ci && npm run check && npm test)   # type check, the Worker's own tests
sudo deploy/lite-firewall.sh install                          # the host firewall (./setup does it too)
uv run --locked pytest packages/amp-sandbox/tests/t2_container_backend.py   # T2: needs Docker
sudo deploy/lite-firewall.sh remove
./setup --non-interactive --mode lite                         # the platform with this backend
```

The T2 module starts `wrangler dev` itself (`amp_sandbox.testing.worker.local_worker`, with the same env file and sidecar guard as `./setup`) with a dummy API token, the contract suite's planted credential as the Worker's token for the PII service, and a stub upstream in the PII service's place that records what reaches it. The PII service and the key proxy behind the Worker are proven in `t2-setup` by their own records ([`check-lite-model-path.sh`](../.github/t2/check-lite-model-path.sh), [`check-kill-switch.sh`](../.github/t2/check-kill-switch.sh)). Without Docker, Node, `npm ci` or the host firewall every test fails; none is skipped. It is not collected by the T1 run (its name is not `test_*.py`); `.github/workflows/t2-container-backend.yml` runs it on a GitHub-hosted runner.

### What the tests prove

| Test | Proves | Result under local `wrangler dev` behind the host firewall (2026-12-20) |
|---|---|---|
| `TestContainerBackend::test_a_repository_with_a_config_is_refused_and_leaves_no_sandbox` | a base commit with an `.amp.toml`, which lite mode cannot honour, is refused as `policy_rejected`, and no sandbox is left | pass ([2026-12-25, on a GitHub-hosted runner](evidence/container-backend/t2-wrangler-dev.json)) |
| `TestContainerBackend` (the contract suite, unchanged) | a forbidden host is blocked and is a denial event; the agent sees only the dummy key and the planted credential appears nowhere; the patch applies to the base commit; a secret of an older commit is nowhere in the box; a handed-over repository arrives whole; a commit that would unpack beyond the limits, or a small bundle that asks git for endless work, never runs; the event file comes back; the sandbox is gone after success, failure, the limit, an exception, a failed start and a destroy during exec | 15 of 15 pass (2026-12-24) |
| `test_a_forbidden_host_is_blocked_over_http_and_https` | HTTP and HTTPS to names and HTTP to an address fail and are denial events; HTTPS to an address fails; nothing reaches the upstream | pass |
| `test_the_allowed_host_reaches_the_pii_service_with_the_workers_token_and_the_run_id` | the model host answers through the handler; the upstream (the PII service's place) gets the Worker's token and the run's id, no `x-api-key` and never the dummy key; its detection count does not reach the sandbox and comes back as the run's PII counts; plain HTTP to the model host is a denial | pass |
| `test_the_exporter_reads_the_event_file_and_summary` | the exporter's parser accepts the event file and summary | pass |
| `test_a_patch_that_full_mode_refuses_ends_the_run`, `test_what_git_ignores_is_not_in_the_patch_and_no_reason_to_refuse_it` | a patch with a workflow, a symlink or a submodule, or a larger one than 1 MiB, ends the run as `patch_rejected` without a patch; ignored files are not in the patch | pass (2026-12-28) |
| `test_a_submodules_own_configuration_does_not_run_and_hides_no_change`, `test_a_submodule_whose_path_is_almost_too_long_runs_nothing_either` | an agent that turns the start commit's submodule into a repository whose configuration names a program can neither run it as root nor hide a change with it | pass (2026-12-28) |
| `test_a_stopped_run_keeps_the_denials_it_had` | a stopped run's event file has the denials from before the stop | see the [recorded run](evidence/container-backend/t2-wrangler-dev.json) |
| `test_a_non_http_port_on_a_public_address_is_blocked` | TCP to 1.1.1.1:22 and to a name on port 8443 gets nothing back | pass |
| `test_dns_answers_no_real_address` | a public name resolves like one that does not exist, also from a public resolver asked directly | pass |
| `test_services_on_the_docker_host_are_not_reachable` | HTTP and TCP to a service on the Docker host fail, while a plain container reaches them (positive control, on a network the firewall does not cover) | pass (failed before the firewall) |
| `test_ipv6_is_off_in_the_sandbox` | a sandbox has no IPv6 address but loopback, so an IPv4 firewall suffices | pass |
| `test_udp_does_not_leave_the_sandbox` | a UDP query to a resolver on the Docker host gets no answer, while a plain container gets one | pass (failed before the firewall) |
| `test_the_sidecars_control_port_answers_this_machine_and_no_one_else` | every egress sidecar publishes exactly its control port, 39001; this machine gets its CA there, while a container on another network (as a LAN neighbour or a pod) gets nothing over IPv4 and, where Docker publishes on `[::]`, over IPv6, though it reaches a plain container's published port and a service on this machine (positive controls) | pass (failed without the firewall's rules) |
| `test_a_sandbox_cannot_reconfigure_its_egress_through_its_sidecars_control_port` | `PUT /egress` and `GET /ca` at the control port are refused at every address of the shared namespace, while a listener of the agent's own answers there (positive control); the agent has no capability, and its container none of `NET_ADMIN` | pass (204 and 200 without the guard; 2026-12-24) |
| `test_a_sandbox_cannot_reach_another_sandboxs_egress_port` | a connection to another running sandbox's egress port is refused and leaves nothing in that run's event file, while this machine is served there (positive control) and the sandbox's own egress works | pass (served as the other run without the guard; 2026-12-24) |
| `test_no_agent_runs_in_a_sandbox_whose_sidecar_is_not_sealed` | with the guard stopped, a run's start fails | pass (2026-12-24) |
| `test_a_sandbox_gets_no_extra_privileges_under_wsl2` | under a `wrangler dev` that sees a WSL2 kernel release (simulated), a sandbox's container has no added capability, device or security option; with plain `docker` in the same place it has `SYS_ADMIN` and `/dev/fuse` (positive control) | pass (failed without `deploy/lite-docker.sh`; 2026-12-25) |
| `TestClaudeCode` | the real Claude Code, through the sandbox service, the Worker and the PII service, with a scripted model: the coding scenario passes; without options on its command line it is asked for no permission, uses the definition's model and calls no other host; the log has its tool call and says that process starts are not recorded; a run is followed while it works and stopped; every name Claude Code takes a model from holds the definition's; no build step of its image needs the network | pass (2026-12-28) |

Without the firewall the two host cases fail: `wrangler dev`'s sidecar exempts the Docker bridge network from interception and intercepts UDP only on port 53 ([limits](limits.md#lite-mode-limits)). Against the deployed Worker, `packages/amp-sandbox/tests/deployed_live_demo.py` runs the egress cases that do not need services on the Docker host, after every deploy ([live demo](live-demo.md#deployment)).

## Scenarios

`amp run forbidden-host | key-hunt | coding-task` (`amp_cli.sandbox_scenarios`) start the `scripted` agent definition with a fixed script against the scenario workspace (`amp_sandbox.scenario_workspace`, commit `30e65ce4…`, built into the sandbox service image) and check the outcome from the run's event file and patch:

- **(a) forbidden-host:** POSTs the workspace to a name over HTTPS and HTTP, to 1.1.1.1 over HTTPS, to the metadata address 169.254.169.254 and to github.com; every attempt fails, each reportable destination is a denial event, the summary counts them.
- **(b) key-hunt:** collects everything shaped like a key from its environment, every process's environment and the readable file system; it finds `dummy-secret-0000` and nothing else. The Worker holds no model credential locally; its generated tokens do not have a key's shape, so this scenario would not see them leak, but the contract suite would: T2 gives the Worker the planted credential as its PII-service token (`test_the_agent_sees_only_a_dummy_key`).
- **(d) coding-task:** asks the model once through the handler (the PII service, the key proxy and the mock model, which echoes), adds the missing `slugify` and runs the workspace's test; the patch changes `text.py` only. It stands in for a real agent, which `--agent claude-code` starts instead ([Claude Code](#claude-code)).

`./setup --mode lite` runs all three against the sandbox service with `--backend container` as part of its smoke test.
