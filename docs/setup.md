# Setup and teardown

Status: skeleton. `./setup` installs k3s and the platform's services so far (mock model, key proxy, PII service, RAG agent, sandbox service, exporter), and verifies them with the PII round trip; full and lite mode deploy the same stack and differ in the sandbox backend: lite mode runs the [container backend](container-backend.md) under `wrangler dev` on this machine and adds scenarios (a), (b) and (d) to the smoke test; full mode keeps the fake backend until the microVM backend lands. The microVM backend, monitoring (Langfuse, Prometheus, Grafana, Alertmanager), Ollama and `--corpus job-radar` come in later blocks. Spec: [Setup and teardown](spec/amp.md#setup-and-teardown), [Modes, platforms and machine](spec/amp.md#modes-platforms-and-machine), user stories 1 to 12.

```sh
./setup                                   # asks for the mode
./setup --non-interactive --mode lite     # asks nothing; CI
./teardown
```

## What `./setup` does

Every step checks its target state first. It ends with `[already done]` when the state was there, `[done]` when it changed something, or `[ok]` for a check, and then says what now runs and how to look at it. A second run prints no `[done]`, and a run after a failure repairs.

| # | Step | Target state |
|---|---|---|
| 1 | KVM | `/dev/kvm` exists, your user is in `kvm` (in the database and in this login), and it opens read-write. Otherwise it prints the fix (`sudo usermod -aG kvm "$USER"`, then a new login or `wsl --shutdown`; on WSL2 `nestedVirtualization=true`) and offers lite mode only. |
| 2 | Machine size | Cores, RAM and free disk under `/var/lib` against the proposed minimums (full: 8 cores, 32 GB, 24 GB on WSL2, 150 GB; lite: 6 cores, 24 GB, 60 GB). On WSL2 it prints the `.wslconfig` lines. Below the lite minimum it stops, unless `--allow-undersized`. |
| 3 | Tools | `curl`, `tar`, `gzip`, `sha256sum`, `base64`, `git`, `docker` with a running daemon, `sudo` unless root, and systemd as init when k3s must be installed. Lite mode also needs Node.js 22 with npm (checked after the mode is known). |
| 4 | Mode | `--mode`, else the last run's mode, else asked (full when KVM works). Full mode without KVM stops with the fix. |
| 5 | Pinned tools | helm, helmfile and the helm-diff plugin at the versions and SHA-256 in [`deploy/pins.env`](../deploy/pins.env), into the state directory. |
| 6 | k3s | k3s at the pinned version, with its install script checked against its pinned SHA-256; no Traefik and no ServiceLB, because AMP exposes nothing. A k3s that was already there is used and left in place by teardown. Then a private copy of the kubeconfig, and the node Ready. |
| 7 | Images | Each AMP image, tagged `src-<digest of the sources it is built from>`, built with docker if needed and imported into k3s. No registry, nothing pushed. |
| 8 | Namespaces | `amp` and `amp-runs` from [`deploy/namespaces.yaml`](../deploy/namespaces.yaml), enforcing the restricted Pod Security Standard. |
| 9 | Placeholder secrets | `amp/amp-model-credential` (the key proxy's credential) with `dummy-secret-0000` and `amp/amp-rag-postgres` (the RAG agent's Postgres password) with `dummy-postgres-0000`, never overwritten. In lite mode also `amp/amp-sandbox-worker-token` (the sandbox service's token for the Worker) with `dummy-worker-token-0000`. |
| 9b | Container backend (lite mode) | [`deploy/lite.sh`](../deploy/lite.sh): the Worker's pinned packages (`npm ci` in `workers/sandbox`, redone when its lock changes); the mock model as the Worker's model upstream, a Docker container on `127.0.0.1:18080`; the Worker under `wrangler dev` in the background on k3s's `cni0` address, port 8787, which only pods and this machine reach, with the dummy token and the dummy model credential `dummy-worker-credential-0000` on its command line. Restarted when anything under `workers/sandbox` changes. |
| 10 | Platform | `helmfile diff`, then one `helmfile apply` of [`deploy/helmfile.yaml`](../deploy/helmfile.yaml) if anything differs (`helmfile sync` when a release's last upgrade failed). |
| 11 | Smoke test | Scenario (c), the PII round trip, as `helm test amp-smoke`; the result goes to [`docs/evidence/setup/smoke-pii-round-trip.json`](evidence/setup/smoke-pii-round-trip.json). Skipped when it already passed for the same mode, k3s, images and `deploy/` (`--rerun-smoke` forces it). |
| 11b | Sandbox scenarios (lite mode) | (a) `forbidden-host`, (b) `key-hunt` and (d) `coding-task`: `amp run <scenario>` from the CLI image on this machine, through a port-forward to the sandbox service, which runs them with the container backend; results to `docs/evidence/setup/smoke-<scenario>.json`. Skipped like step 11, and also when `workers/sandbox` is unchanged. |
| 12 | No real key | [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh): every Opaque Secret value in `amp` and `amp-runs` is a `dummy-…`, and nothing shaped like an Anthropic key is in any Secret, ConfigMap, Helm release record or pod spec of the cluster. |

Namespaces and the placeholder secrets come before `helmfile apply`, not after it as the spec lists them: the key proxy and Postgres cannot start without them, and a secret value must not pass through Helm, whose release records store every value they render.

### State on the machine

Everything setup creates outside the cluster and this checkout is under `${XDG_STATE_HOME:-~/.local/state}/amp` (`AMP_STATE_DIR` overrides it): the pinned tools, Helm's own directories, the kubeconfig (mode 0600), the chosen mode, the list of images setup built, the marker that setup installed k3s, the logs of the last `helmfile` and smoke runs, and in lite mode `lite/` (wrangler's pid, log and Durable Object state). Outside it: `workers/sandbox/node_modules` in this checkout, the `amp-lite-model` container, and while `wrangler dev` runs, one sandbox container and one egress sidecar per run (`docker ps --filter name=-amp-sandbox-RunSandbox-`). The kubeconfig k3s writes stays root-only.

### What `./teardown` does

0. Lite mode: `wrangler dev` (which removes its containers), any sandbox container it left, and the `amp-lite-model` container.
1. If setup installed k3s, `k3s-uninstall.sh`, which removes every release, image and volume with it. If k3s was there before, `helmfile destroy`, the two namespaces (with the placeholder secrets) and AMP's images in k3s; k3s stays.
2. The images setup built with docker. Docker's build cache is docker's own (`docker builder prune`).
3. The state directory.
4. A check that nothing is left: no state directory, no `wrangler dev` of `workers/sandbox`, no lite-mode container, no `localhost/amp/*` docker image, and no k3s binary, unit or data (when setup installed it) or no AMP namespace, cluster role or image in the remaining k3s.

Evidence in `docs/evidence/` is part of the repository and stays.

## Charts

One chart per AMP service under [`deploy/charts/`](../deploy/charts/) and one helmfile release each, instead of one umbrella chart. A release is diffed, upgraded and rolled back on its own, `helmfile apply` touches only what changed, and the credential path (the key proxy's chart) stays small enough to review in one sitting. The RAG agent was added this way: one chart, one release, and Postgres with pgvector as a third-party release.

| Release | Chart | What it deploys |
|---|---|---|
| `amp-base` | `amp-base` | Default deny (ingress and egress) and cluster DNS for both namespaces, the `forwarder` service account in `amp-runs`, and run pods' egress to the PII service. |
| `amp-mock-model` | `amp-mock-model` | The mock model, the key proxy's upstream. As a service it echoes messages that start with `Echo: `. |
| `amp-key-proxy` | `amp-key-proxy` | The key proxy, its configuration, and the credential mounted from `amp-model-credential`. |
| `amp-pii-redis` | `cloudpirates/redis` 0.42.6 | Redis for the pseudonym mapping: one instance, no persistence, no password. |
| `amp-pii-service` | `amp-pii-service` | The PII service, a cluster role that can only create TokenReviews, and the policy that closes its Redis to everyone else. |
| `amp-rag-postgres` | `cloudpirates/postgres` 0.24.1 | Postgres with pgvector (the image CI pins), no persistence: the RAG agent ingests the corpus at every start. |
| `amp-rag-agent` | `amp-rag-agent` | The RAG agent with its own service account (the PII service's `--rag-agent-account`) and a projected token; its DSN is put together in the pod from the dummy password, and the policy that closes Postgres to everyone else. |
| `amp-sandbox-service` | `amp-sandbox-service` | The sandbox service with the fake backend, or in lite mode the container backend (state values `sandbox.backend`, `sandbox.workerAddress`, [`values/sandbox-service.yaml.gotmpl`](../deploy/values/sandbox-service.yaml.gotmpl)), and the reviewed agent definitions ([`agents.toml`](../deploy/charts/amp-sandbox-service/agents.toml)), now with `scripted` for the scenarios. |
| `amp-exporter` | `amp-exporter` | The exporter, with an empty run store until MinIO arrives. |
| `amp-smoke` | `amp-smoke` | The scenario pods, as Helm tests, and a ConfigMap naming them and their image. |

AMP's own images are referenced as `localhost/amp/<name>:<tag>` with `imagePullPolicy: Never`, so the cluster runs exactly what setup imported and never pulls a look-alike. When images are published to GHCR (signed, pinned by digest), `image.digest` takes over. Third-party charts are pinned by version and their images by digest in the chart. Every pod runs as UID 65532 with a read-only root filesystem, no capabilities, no privilege escalation and the runtime's default seccomp profile.

### Network

| Pods | Ingress from | Egress to |
|---|---|---|
| run pods (`amp-runs`, `app.kubernetes.io/component=run`) | nobody | the PII service |
| PII service | run pods, the RAG agent | the key proxy, its Redis, the API server (TokenReview) |
| RAG agent | nobody (a port-forward) | the PII service, its Postgres |
| its Postgres | the RAG agent | nothing |
| its Redis | the PII service | nothing |
| key proxy | the PII service | its upstream (the mock model; values `upstream.egress` for Ollama or Anthropic) |
| mock model | the key proxy | nothing |
| sandbox service | nobody (the CLI comes through a port-forward) | nothing; in lite mode the Worker's address and port on the node |
| exporter | nobody (the CLI comes through a port-forward) | nothing |

Every pod also reaches cluster DNS. The API server rule names its real address, because a NetworkPolicy sees the address behind the `kubernetes` Service; setup reads it from the cluster and passes it as a state value. [`deploy/check-network-policies.sh`](../deploy/check-network-policies.sh) proves the table with probe pods that wear each component's labels.

## The smoke test

`amp run pii-round-trip` (`packages/amp-cli/src/amp_cli/scenarios.py`) runs in a pod with the forwarder's service account and a projected token for the audience `amp-pii-service`, so the PII service authenticates it with TokenReview exactly as it will a run's forwarder. It sends one message with invented PII (names, an e-mail address, a phone number, an IBAN), once as JSON and once streamed, through PII service and key proxy to the mock model. The mock's echo carries what the model received, base64-encoded, which re-identification cannot touch. The scenario passes when the model received pseudonyms of every planted type and no planted value, when both answers hold every planted value again, and when the pseudonyms are the same in both calls of the session. The evidence holds the checks and the model's view with the pseudonyms' random tags blanked out, so it changes only when the platform does.

## T2 in CI

[`.github/workflows/t2-setup.yml`](../.github/workflows/t2-setup.yml) runs on a GitHub-hosted runner: `./setup --non-interactive --mode lite --allow-undersized` (k3s, image builds and imports, the container backend's Worker, the platform, the smoke test with scenarios (a) to (d)), uploads the evidence, runs `./setup` again and fails on any `[done]`, proves the NetworkPolicies, proves that the no-real-key check catches a planted non-dummy value and a planted key-shaped value, runs `./teardown` twice and checks that nothing is left on the runner.

[`.github/workflows/t2-container-backend.yml`](../.github/workflows/t2-container-backend.yml) runs the container backend's own T2 on a GitHub-hosted runner: the Worker's type check and tests, then the `SandboxBackend` contract suite and the egress test under `wrangler dev` ([container backend](container-backend.md#what-the-tests-prove)).

## Limits

- Images are built on the machine, so docker is needed in both modes until AMP's images are published.
- Lite mode's sandboxes run in this machine's Docker; under `wrangler dev` they reach the Docker bridge network and send UDP: see [lite mode limits](limits.md#lite-mode-limits).
- The sandbox service image installs `git` from Debian's archive at build time (the backends check out workspaces with it).
- Pins with a SHA-256 (`deploy/pins.env`, the k3s install script) need the new SHA-256 by hand when Renovate raises the version.
- New pods are unfiltered for a few seconds, and the key proxy can reach cluster DNS: see [limits](limits.md#network-limits).
- The machine minimums are the spec's proposals until block 1 measures them.
