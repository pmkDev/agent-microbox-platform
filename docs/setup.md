# Setup and teardown

Status: skeleton. `./setup` installs k3s and the platform's services so far (mock model, key proxy, PII service, RAG agent, sandbox service, exporter), and verifies them with the PII round trip; full and lite mode deploy the same stack and differ in the sandbox backend: lite mode runs the [container backend](container-backend.md) under `wrangler dev` on this machine and adds scenarios (a), (b) and (d) to the smoke test; full mode keeps the fake backend until the microVM backend lands. With an NVIDIA GPU, Ollama on the host can replace the mock model as the key proxy's upstream ([The Ollama option](#the-ollama-option)). The microVM backend, monitoring (Langfuse, Prometheus, Grafana, Alertmanager) and `--corpus job-radar` come in later blocks. Spec: [Setup and teardown](spec/amp.md#setup-and-teardown), [Modes, platforms and machine](spec/amp.md#modes-platforms-and-machine), user stories 1 to 12.

```sh
./setup                                   # asks for the mode
./setup --non-interactive --mode lite     # asks nothing; CI
./setup --upstream ollama                 # Ollama on the GPU as the model upstream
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
| 4b | Model upstream | `--upstream mock\|ollama`, else the last run's, else asked when `nvidia-smi` finds an NVIDIA GPU, else `mock`. `ollama` without a GPU stops. |
| 5 | Pinned tools | helm, helmfile and the helm-diff plugin at the versions and SHA-256 in [`deploy/pins.env`](../deploy/pins.env), into the state directory. |
| 6 | k3s | k3s at the pinned version, with its install script checked against its pinned SHA-256; no Traefik and no ServiceLB, because AMP exposes nothing. A k3s that was already there is used and left in place by teardown. Then a private copy of the kubeconfig, and the node Ready. |
| 6b | Ollama | Only with `--upstream ollama`: Ollama installed (only if missing) and at least 0.14.0, configured to listen only on k3s's pod-network bridge, answering there and not at the node address, with the pinned model pulled. With `mock`, setup's Ollama configuration is removed if an earlier run made it. See [The Ollama option](#the-ollama-option). |
| 7 | Images | Each AMP image, tagged `src-<digest of the sources it is built from>`, built with docker if needed and imported into k3s. No registry, nothing pushed. |
| 8 | Namespaces | `amp` and `amp-runs` from [`deploy/namespaces.yaml`](../deploy/namespaces.yaml), enforcing the restricted Pod Security Standard. |
| 9 | Placeholder secrets | `amp/amp-model-credential` (the key proxy's credential) with `dummy-secret-0000` and `amp/amp-rag-postgres` (the RAG agent's Postgres password) with `dummy-postgres-0000`, never overwritten. In lite mode also `amp/amp-sandbox-worker-token` (the sandbox service's token for the Worker) with `dummy-worker-token-0000`. |
| 9b | Container backend (lite mode) | [`deploy/lite.sh`](../deploy/lite.sh): the Worker's pinned packages (`npm ci` in `workers/sandbox`, redone when its lock changes); the mock model as the Worker's model upstream, a Docker container on `127.0.0.1:18080`; the Worker under `wrangler dev` in the background on k3s's `cni0` address, port 8787, which only pods and this machine reach, with the dummy token and the dummy model credential `dummy-worker-credential-0000` on its command line. Restarted when anything under `workers/sandbox` changes. |
| 10 | Platform | `helmfile diff`, then one `helmfile apply` of [`deploy/helmfile.yaml`](../deploy/helmfile.yaml) if anything differs (`helmfile sync` when a release's last upgrade failed). |
| 11 | Smoke test | Scenario (c), the PII round trip, as `helm test amp-smoke`; the result goes to [`docs/evidence/setup/smoke-pii-round-trip.json`](evidence/setup/smoke-pii-round-trip.json). Skipped when it already passed for the same mode, k3s, images and `deploy/` (`--rerun-smoke` forces it). With Ollama, whose answers have no echo to check, one model call through PII service and key proxy instead (below). |
| 11b | Sandbox scenarios (lite mode) | (a) `forbidden-host`, (b) `key-hunt` and (d) `coding-task`: `amp run <scenario>` from the CLI image on this machine, through a port-forward to the sandbox service, which runs them with the container backend; results to `docs/evidence/setup/smoke-<scenario>.json`. Skipped like step 11, and also when `workers/sandbox` is unchanged. |
| 12 | No real key | [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh): every Opaque Secret value in `amp` and `amp-runs` is a `dummy-…`, and nothing shaped like an Anthropic key is in any Secret, ConfigMap, Helm release record or pod spec of the cluster. |

Namespaces and the placeholder secrets come before `helmfile apply`, not after it as the spec lists them: the key proxy and Postgres cannot start without them, and a secret value must not pass through Helm, whose release records store every value they render.

### State on the machine

Everything setup creates outside the cluster and this checkout is under `${XDG_STATE_HOME:-~/.local/state}/amp` (`AMP_STATE_DIR` overrides it): the pinned tools, Helm's own directories, the kubeconfig (mode 0600), the chosen mode and upstream, the list of images setup built, the markers that setup installed k3s or Ollama or pulled the model, the logs of the last `helmfile` and smoke runs, and in lite mode `lite/` (wrangler's pid, log and Durable Object state). The one exception is Ollama's systemd drop-in, `/etc/systemd/system/ollama.service.d/amp.conf`. The kubeconfig k3s writes stays root-only. In lite mode also outside it: `workers/sandbox/node_modules` in this checkout, the `amp-lite-model` container, and while `wrangler dev` runs, one sandbox container and one egress sidecar per run (`docker ps --filter name=-amp-sandbox-RunSandbox-`).

### What `./teardown` does

0. Lite mode: `wrangler dev` (which removes its containers), any sandbox container it left, and the `amp-lite-model` container.
1. If setup installed k3s, `k3s-uninstall.sh`, which removes every release, image and volume with it. If k3s was there before, `helmfile destroy`, the two namespaces (with the placeholder secrets) and AMP's images in k3s; k3s stays.
2. The images setup built with docker. Docker's build cache is docker's own (`docker builder prune`).
3. Ollama: the model if setup pulled it, all of Ollama (unit, binary, libraries, user, models) if setup installed it, else only setup's drop-in, and Ollama restarted with its own configuration.
4. The state directory.
5. A check that nothing is left: no state directory, no `wrangler dev` of `workers/sandbox`, no lite-mode container, no `localhost/amp/*` docker image, no Ollama drop-in (nor Ollama, when setup installed it), and no k3s binary, unit or data (when setup installed it) or no AMP namespace, cluster role or image in the remaining k3s.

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
| key proxy | the PII service | its upstream: the mock model, or with `--upstream ollama` Ollama on the host's pod-network gateway (e.g. `10.42.0.1`), port 11434 only (values `upstream.egress`) |
| mock model | the key proxy | nothing |
| sandbox service | nobody (the CLI comes through a port-forward) | nothing; in lite mode the Worker's address and port on the node |
| exporter | nobody (the CLI comes through a port-forward) | nothing |

Every pod also reaches cluster DNS. The API server rule names its real address, because a NetworkPolicy sees the address behind the `kubernetes` Service; setup reads it from the cluster and passes it as a state value. [`deploy/check-network-policies.sh`](../deploy/check-network-policies.sh) proves the table with probe pods that wear each component's labels. It reads the key proxy's upstream from its deployed configuration: with Ollama, the key proxy must reach Ollama and no longer the mock, and no other pod may reach Ollama.

## The smoke test

`amp run pii-round-trip` (`packages/amp-cli/src/amp_cli/scenarios.py`) runs in a pod with the forwarder's service account and a projected token for the audience `amp-pii-service`, so the PII service authenticates it with TokenReview exactly as it will a run's forwarder. It sends one message with invented PII (names, an e-mail address, a phone number, an IBAN), once as JSON and once streamed, through PII service and key proxy to the mock model. The mock's echo carries what the model received, base64-encoded, which re-identification cannot touch. The scenario passes when the model received pseudonyms of every planted type and no planted value, when both answers hold every planted value again, and when the pseudonyms are the same in both calls of the session. The evidence holds the checks and the model's view with the pseudonyms' random tags blanked out, so it changes only when the platform does.

## The Ollama option

`./setup --upstream ollama` makes Ollama on this machine the key proxy's upstream, so coding agents and the RAG agent run against a real open-weights model, with no key anywhere (spec, user story 11). It needs an NVIDIA GPU that `nvidia-smi` sees (on WSL2, through the Windows driver). Without `--upstream`, setup asks when it finds a GPU and defaults to the mock model; the choice is kept for later runs.

What setup does for it (step 6b), each part idempotent:

1. **Ollama.** One that is installed is used, if it is at least 0.14.0, the first with the Anthropic Messages API, and runs as the systemd unit `ollama`, as Ollama's installer sets it up. A missing one is installed from the release pinned in [`deploy/pins.env`](../deploy/pins.env) (`OLLAMA_VERSION`, with its SHA-256; until `OLLAMA_SHA256` is filled in, setup asks you to install Ollama yourself), and teardown uninstalls it.
2. **Its configuration**, as the drop-in `/etc/systemd/system/ollama.service.d/amp.conf`, which teardown removes:
   - `OLLAMA_HOST=<gateway>:11434`, where the gateway is the host's address on k3s's pod-network bridge `cni0` (usually `10.42.0.1`). Ollama runs on the host, outside k3s, and listens on loopback by default, which pods cannot reach. On the bridge pods reach it without leaving the pod network, and the LAN-facing interfaces do not carry the address. Setup reads it from `cni0` (`ip -4 addr show cni0`) and checks it lies in the node's pod CIDR. `cni0` exists only once k3s runs a pod, so this step comes after the node is Ready and waits up to 3 minutes for the bridge; a k3s without flannel has none, and then setup stops: there is no fallback to a wider address. On WSL2 k3s runs inside the WSL VM, so `cni0` is local there too. Ollama then no longer answers on loopback: use `export OLLAMA_HOST=<gateway>:11434` for your own `ollama` commands. Setup checks that Ollama does not answer at the node address. Ollama has no authentication: see [limits](limits.md#ollama-limits).
   - `After=k3s.service`, `Restart=always`, `RestartSec=5`, `StartLimitIntervalSec=0`: at boot the bridge address appears only with k3s's pod network, so Ollama fails to bind until then and retries without giving up.
   - `OLLAMA_CONTEXT_LENGTH=65536`. Ollama's default for a 16 GB card is 4096 tokens, and it cuts longer prompts off without an error; Claude Code's system prompt and tools alone are about 20k tokens, and Ollama recommends at least 64k for it. 64k is what fits on 16 GB next to the model.
   - `OLLAMA_NUM_PARALLEL=1`: every parallel request gets a context cache of its own, and there is room for one.
3. **Reachable on the bridge and only there**: it answers at `http://<gateway>:11434`, where the key proxy calls it, and not at the node's InternalIP.
4. **The model**, `gpt-oss:20b` (`OLLAMA_MODEL`), pulled if missing (about 14 GB); teardown removes it only if setup pulled it. Its manifest digest is pinned in `OLLAMA_MODEL_DIGEST`; while that is empty, setup prints the digest it found so it can be pinned.
5. **The platform** with `upstream.name: ollama` (a state values file): the key proxy calls `http://<gateway>:11434` with no credential (no Secret is mounted) and `count_tokens = false`, its NetworkPolicy allows exactly `<gateway>/32` port 11434, and the RAG agent asks for `gpt-oss:20b`. The mock model still runs, unreachable.
6. **The smoke test** becomes one model call through the deployed chain, as a run's forwarder makes it: a forwarder token from `kubectl create token` (TokenReview), the PII service through a port-forward, the key proxy, Ollama. The answer is in `ollama-smoke.json` in the state directory.

The gateway is the first address of the node's pod CIDR, which k3s keeps across restarts, so a changing node address (WSL2 after `wsl --shutdown`) does not affect it. This narrows the spec, which says the key proxy reaches Ollama "at the node address": the node address is the LAN-facing one, and an unauthenticated model server must not listen there.

### Why gpt-oss:20b

On the reference machine's 16 GB GPU, the model has to fit with a 64k context, and Claude Code depends on tool calling that holds up over many turns.

- **gpt-oss:20b** (OpenAI, Apache 2.0): a mixture of experts with 3.6B of 21B parameters active, trained with its expert weights in MXFP4, so Ollama's 13 GB is the model as released, not a lossy quantization. Half its layers attend to a window of 128 tokens, so a 64k cache needs about 1.5 GB: model and cache stay on the GPU. Tool calling and reasoning are trained in, and it has a 128k context.
- `qwen3-coder:30b` and `glm-4.7-flash` are strong agentic coders, but at 4 bits about 19 GB: part of them runs on the CPU on a 16 GB card.
- `devstral-small-2` (24B) fits at 4 bits (about 15 GB), but leaves no room for a 64k cache.

A 24 GB card fits the larger ones: change `OLLAMA_MODEL` (and clear `OLLAMA_MODEL_DIGEST`) and rerun `./setup`.

### The reference-machine test

The conformance suite's non-streaming and streaming cases (plain, multi-turn, system prompt, tool round trip, streamed text, streamed tool use) through forwarder -> PII service -> key proxy -> Ollama, each compared with the same request sent to Ollama directly. The forwarder is its real binary on the host, with a real forwarder token; PII service and key proxy are the deployed ones, so the key proxy's NetworkPolicy is on the path. A real model words its answers differently every time, and through the PII service it reads pseudonyms, so the comparison is by shape: status, streaming, stop reason, the tools called with complete input, a text answer, counted output tokens. It also proves that `count_tokens` is refused before Ollama.

GitHub's runners have no GPU, so it runs only on the reference machine, after `./setup --upstream ollama`:

```sh
uv run --locked pytest -m reference_machine crates/forwarder/tests/conformance/test_ollama_reference.py
```

A plain `pytest` run leaves it out (marker `reference_machine`). Invoked as above, it fails, never skips, when the platform or Ollama is not there. `KUBECTL` and `KUBECONFIG` override `k3s kubectl` and setup's kubeconfig. Without a GPU, `test_ollama_chain.py` runs the same suite in T1 against a fake Ollama with Ollama's quirks.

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
- The Ollama upstream is proven only on the reference machine, not in CI; its limits are in [limits](limits.md#ollama-limits).
