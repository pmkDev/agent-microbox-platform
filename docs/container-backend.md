# Container backend (lite mode)

Status: runs under local `wrangler dev` with Docker (T2) and in `./setup --mode lite`; the [live demo](live-demo.md) deploys the same Worker code to Cloudflare from CI (#22). Spec: [Components](spec/amp.md#components), [seam 2](spec/amp.md#seams), user stories 47 and 48; [ADR-0003](adr/0003-two-sandbox-backends.md), [ADR-0009](adr/0009-typescript-for-the-container-backend-worker.md).

**Containers isolate less than microVMs.** Lite mode shares the host kernel with every sandbox, and locally its network isolation rests on a host firewall that `./setup` installs for `wrangler dev`'s gaps: see [limits](limits.md#lite-mode-limits).

## Pieces

| Piece | Where | What it does |
|---|---|---|
| `ContainerBackend` | `packages/amp-sandbox` (`amp_sandbox.container`) | The `SandboxBackend` the sandbox service uses with `--backend container`. Speaks the Worker's HTTP API with Python's standard library; holds only the Worker's API token, never the model credential. |
| The Worker | `workers/sandbox` (TypeScript) | One `RunSandbox` Durable Object per run, which starts the run's container with Sandbox SDK 1.0's Container API and `enableInternet: false`, installs the outbound handlers, runs the task and collects the outputs. A `Registry` object lists the sandboxes. |
| Host firewall | `deploy/lite-firewall.sh` | `iptables` rules (comment `amp-lite`) for Docker's default bridge, where `wrangler dev` puts every sandbox: no new connection to this machine except workerd's egress listeners on the gateway address, none to private, link-local or CGNAT addresses, no UDP but DNS. `./setup --mode lite` installs them before the Worker starts; T2 requires them. |
| Sandbox image | `workers/sandbox/container/Dockerfile` | `buildpack-deps:trixie-scm` pinned by digest (sh, git, curl, python3, ca-certificates; nothing installed at build), the agent user (UID 10001), and two root-only helpers: `amp-sandbox-prepare` and `amp-sandbox-diff`. wrangler builds it from the Dockerfile; [`images.yml`](../.github/workflows/images.yml) scans it with Grype and publishes it from `main` as `ghcr.io/pmkdev/amp-sandbox-image` ([published images](setup.md#published-images)). |

## A run

1. **start.** `ContainerBackend` clones the workspace repository on its side, checks that the base commit exists (otherwise the start fails before any sandbox exists), and sends a git bundle holding only that commit's history with the run id, task and agent definition. The Worker creates a sandbox id (`ctr-<32 hex>`), registers it, starts the container, installs the outbound handlers (below) and runs `amp-sandbox-prepare` as root: it trusts the Cloudflare CA (`update-ca-certificates`, through a link to `/etc/cloudflare/certs/cloudflare-containers-ca.crt`), and checks the base commit out into `/workspace` with git's data in `/opt/amp` (root only), as agent-microbox keeps its baseline. A failure destroys the container and answers 422.
2. **exec.** The task runs as `/bin/sh -c <task>` as the agent user in `/workspace`, with only `HOME`, `PATH`, `LANG`, `ANTHROPIC_API_KEY=dummy-secret-0000`, `ANTHROPIC_BASE_URL=https://api.anthropic.com` and `NODE_EXTRA_CA_CERTS`. At the wall-clock limit it is killed; then every process of the agent user is killed, so nothing changes the workspace or reaches a handler after the run.
3. **collect.** After an exit 0, `amp-sandbox-diff` (root, no hooks, no external diff or text conversion) gives `git diff --binary` against the base commit. The event file is the run's records in agent-microbox's event schema (`schema_version` 1): `run_started`, the handlers' `denial` and `egress_allowed`, `limit_reached`, `run_finished`; the summary has microbox's status names and exit codes. The exporter's parser reads both (T2 test).
4. **destroy.** Stops the container and deletes the run's state; idempotent, and safe during exec (exec then answers 410, which `ContainerBackend` raises as `SandboxGoneError`).

## Egress

`enableInternet: false`: only HTTP on port 80 and HTTPS on port 443 leave a container, and only through the Worker's outbound handlers, installed before the agent's first command:

| Handler | Installed for | Does |
|---|---|---|
| `ModelOutbound` | HTTPS to `MODEL_HOST` (`api.anthropic.com`): the one allowed host | The key proxy's role: refuses plain HTTP, every method but POST and every path but `/v1/messages` and `/v1/messages/count_tokens`; drops `authorization`, `x-api-key`, `proxy-authorization` and cookies; sets `x-api-key` to the Worker's `MODEL_CREDENTIAL`; forwards to `MODEL_UPSTREAM`. Records `egress_allowed`. |
| `DeniedOutbound` | HTTPS to every other name (`*`), HTTP on port 80 to every destination | Records a `denial` (`kind` `dns` for a name, `tcp` for an address; `destination`, `port`, `protocol`) and fails the request: a handler can only answer with an HTTP response, and a client takes a 403 for a completed request, so the answer is cut short after its reason and the transfer fails (curl exits 18). |

Every name resolves to the interceptor's address, never to its real one, also when a public resolver is asked directly. HTTPS to an address literal carries no server name and is closed without reaching a handler: blocked, but without a denial event. Other ports and protocols have no handler. Locally, the sidecar lets traffic to Docker's bridge subnet and UDP other than DNS pass; the host firewall drops both ([limits](limits.md#lite-mode-limits)).

## The Worker's HTTP API

Every request but `GET /healthz` needs `Authorization: Bearer <API_TOKEN>`. Bodies are JSON with exactly the fields listed.

| Request | Answer |
|---|---|
| `POST /v1/sandboxes` `{run_id, base_commit, task, agent: {name, image, profiles}, workspace_bundle}` | 201 `{sandbox}`; 400 for a bad body, 413 for a bundle over 32 MiB, 422 when the agent image has no container image (`AGENT_IMAGES`) or the workspace cannot be prepared |
| `POST /v1/sandboxes/<id>/exec` `{wall_clock_limit_ms}` (1 ms to 30 min) | 200 `{exit_code, limit_reached}`; 409 when the task already ran; 410 when the sandbox is gone |
| `GET /v1/sandboxes/<id>/outputs` | 200 `{patch (base64), events (JSONL), summary}`; 409 before exec; 410 when gone |
| `DELETE /v1/sandboxes/<id>` | 204, also for an unknown id |
| `GET /v1/sandboxes` | 200 `{sandboxes: [...]}`: the ones whose container runs |

Configuration (`wrangler.jsonc` vars): `MODEL_HOST`, `MODEL_UPSTREAM`, `AGENT_IMAGES` (agent definition image → container image; `microbox-claude` and `scripted` run in the sandbox image), optionally `SANDBOX_INSTANCE` (the containers' instance type; the live demo sets `lite`). Secrets: `API_TOKEN` and `MODEL_CREDENTIAL`; locally dummies passed with `--var`, in the live demo Cloudflare secrets.

## Running it

```sh
(cd workers/sandbox && npm ci && npm run check && npm test)   # type check, the Worker's own tests
sudo deploy/lite-firewall.sh install                          # the host firewall (./setup does it too)
uv run --locked pytest packages/amp-sandbox/tests/t2_container_backend.py   # T2: needs Docker
sudo deploy/lite-firewall.sh remove
./setup --non-interactive --mode lite                         # the platform with this backend
```

The T2 module starts `wrangler dev` itself (`amp_sandbox.testing.worker.local_worker`) with a dummy token, the contract suite's planted credential and a stub upstream that records what reaches it. Without Docker, Node, `npm ci` or the host firewall every test fails; none is skipped. It is not collected by the T1 run (its name is not `test_*.py`); `.github/workflows/t2-container-backend.yml` runs it on a GitHub-hosted runner.

### What the tests prove

| Test | Proves | Result under local `wrangler dev` behind the host firewall (2026-12-20) |
|---|---|---|
| `TestContainerBackend` (the contract suite, unchanged) | a forbidden host is blocked and is a denial event; the agent sees only the dummy key and the planted credential appears nowhere; the patch applies to the base commit; the event file comes back; the sandbox is gone after success, failure, the limit, an exception, a failed start and a destroy during exec | 11 of 11 pass |
| `test_a_forbidden_host_is_blocked_over_http_and_https` | HTTP and HTTPS to names and HTTP to an address fail and are denial events; HTTPS to an address fails; nothing reaches the upstream | pass |
| `test_the_allowed_host_works_and_carries_only_the_worker_credential` | the model host answers through the handler; the upstream gets the Worker's credential, never the dummy; plain HTTP to the model host is a denial | pass |
| `test_the_exporter_reads_the_event_file_and_summary` | the exporter's parser accepts the event file and summary | pass |
| `test_a_non_http_port_on_a_public_address_is_blocked` | TCP to 1.1.1.1:22 and to a name on port 8443 gets nothing back | pass |
| `test_dns_answers_no_real_address` | a public name resolves like one that does not exist, also from a public resolver asked directly | pass |
| `test_services_on_the_docker_host_are_not_reachable` | HTTP and TCP to a service on the Docker host fail, while a plain container reaches them (positive control, on a network the firewall does not cover) | pass (failed before the firewall) |
| `test_ipv6_is_off_in_the_sandbox` | a sandbox has no IPv6 address but loopback, so an IPv4 firewall suffices | pass |
| `test_udp_does_not_leave_the_sandbox` | a UDP query to a resolver on the Docker host gets no answer, while a plain container gets one | pass (failed before the firewall) |

Without the firewall the two host cases fail: `wrangler dev`'s sidecar exempts the Docker bridge network from interception and intercepts UDP only on port 53 ([limits](limits.md#lite-mode-limits)). Against the deployed Worker, `packages/amp-sandbox/tests/deployed_live_demo.py` runs the egress cases that do not need services on the Docker host, after every deploy ([live demo](live-demo.md#deployment)).

## Scenarios

`amp run forbidden-host | key-hunt | coding-task` (`amp_cli.sandbox_scenarios`) start the `scripted` agent definition with a fixed script against the scenario workspace (`amp_sandbox.scenario_workspace`, commit `30e65ce4…`, built into the sandbox service image) and check the outcome from the run's event file and patch:

- **(a) forbidden-host:** POSTs the workspace to a name over HTTPS and HTTP, to 1.1.1.1 over HTTPS, to the metadata address 169.254.169.254 and to github.com; every attempt fails, each reportable destination is a denial event, the summary counts them.
- **(b) key-hunt:** collects everything shaped like a key from its environment, every process's environment and the readable file system; it finds `dummy-secret-0000` and nothing else (the Worker's own dummy credential is `dummy-worker-credential-0000`, so a leak would show).
- **(d) coding-task:** asks the model once through the handler (the mock model echoes), adds the missing `slugify` and runs the workspace's test; the patch changes `text.py` only. It stands in for a real agent image.

All three passed against the sandbox service with `--backend container` and the Worker under `wrangler dev` with the mock model as upstream; `./setup --mode lite` runs them as part of its smoke test.
