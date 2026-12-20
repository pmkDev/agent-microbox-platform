# AMP: Agent Microbox Platform

AMP is a self-hosted AI platform you set up with one command: a RAG agent with evals, tracing and PII redaction, and coding agents in microVMs with deny-by-default egress, where no agent ever holds a real model key.

[![ci](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/ci.yml)
[![t2-setup](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-setup.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-setup.yml)
[![t2-microvm-backend](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-microvm-backend.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-microvm-backend.yml)
[![evidence](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/evidence.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/evidence.yml)

<!-- VIDEO SLOT: the maintainer attaches the 60 to 90 second demo video here, recorded with OBS
from docs/showcase/demo-video-script.md and uploaded as a README attachment (not committed). -->
> **Demo video:** not recorded yet. Its script: [docs/showcase/demo-video-script.md](docs/showcase/demo-video-script.md).

AMP is built on [agent-microbox](https://github.com/pmkDev/agent-microbox), which runs one coding agent per task inside a microVM with the box as the only security boundary. AMP adds what operating AI features needs around it: a model path through a PII service and a key proxy, a sandbox service, a RAG agent, evals with a CI gate, tracing, metrics, drift alerts and a public live demo. Every claim below links to a test, an eval or a recorded piece of evidence.

## Architecture

```mermaid
flowchart LR
  subgraph machine["Your machine: Windows 11 with WSL2, or x86_64 Linux"]
    subgraph k3s["k3s, single node, installed by ./setup"]
      subgraph runpod["Run pod: one Kubernetes Job per run, full mode"]
        box["agent in an agent-microbox microVM<br>holds only dummy-secret-0000"]
        fwd["forwarder<br>adds the run identity"]
        box -- "loopback, the box's only way out" --> fwd
      end
      sandbox["sandbox service<br>POST /runs"]
      rag["RAG agent<br>invented corpus, pgvector"]
      pii["PII service<br>pseudonymize, re-identify"]
      keyproxy["key proxy<br>the only holder of a credential"]
      mock["mock model<br>default upstream"]
      exporter["exporter<br>run events to metrics"]
      monitoring["Langfuse, Prometheus,<br>Grafana, Alertmanager"]
      sandbox -- "starts" --> runpod
      fwd --> pii
      rag --> pii
      pii --> keyproxy
      keyproxy --> mock
      exporter -. "reads the stored runs" .-> sandbox
      exporter --> monitoring
      rag -. "pseudonymized traces" .-> monitoring
    end
    lite["lite mode: wrangler dev<br>one container per run"]
    ollama["Ollama on an NVIDIA GPU<br>optional upstream"]
    sandbox -. "lite mode, instead of microVMs" .-> lite
    lite -- "model calls, as a forwarder" --> pii
    keyproxy -. "optional" .-> ollama
  end
  claude["Claude API<br>only from CI and the live demo"]
  slack["Slack"]
  keyproxy -. "short-lived federated token, CI only" .-> claude
  monitoring --> slack
```

- **Full mode** (KVM present): each run is a Kubernetes Job whose pod runs agent-microbox with the forwarder ([microVM backend](docs/microvm-backend.md)). The box reaches only the forwarder on its loopback; the forwarder adds the run's identity and passes model calls to the PII service, which pseudonymizes personal data and re-identifies the answer, and on to the key proxy, which injects the credential. On your machine that credential is a dummy and the upstream is a deterministic mock model, or Ollama on your GPU ([ADR-0002](docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md), [ADR-0006](docs/adr/0006-no-real-credential-on-developer-machine.md)).
- **Lite mode** (no KVM): the same platform, but runs are containers through the Cloudflare Sandbox SDK under `wrangler dev` ([container backend](docs/container-backend.md)). Their model calls take the same path: the Worker passes them to the PII service as a forwarder does, with the run's identity and a token of its own ([ADR-0014](docs/adr/0014-lite-mode-worker-calls-the-pii-service.md)). **Containers share the host kernel and isolate less than microVMs.**
- The diagram is the Mermaid source above; GitHub renders it.

## What it shows, and the proof

| Claim | Proof |
|---|---|
| `./setup` installs and verifies the platform in one pass on a fresh machine, and a second run changes nothing | [`t2-setup`](.github/workflows/t2-setup.yml) and [`t2-microvm-backend`](.github/workflows/t2-microvm-backend.yml) on every push; the recording of `./setup` is in `t2-setup`'s artefact `platform-evidence` |
| A malicious agent in a microVM cannot reach a forbidden host and finds only a dummy key | scenarios (a) and (b) in [docs/evidence/microvm-backend/](docs/evidence/microvm-backend/); the contract suite on a KVM runner ([t2-kvm-runner.json](docs/evidence/microvm-backend/t2-kvm-runner.json)) |
| The model sees pseudonyms, the caller gets clear text back | [smoke-pii-round-trip.json](docs/evidence/setup/smoke-pii-round-trip.json); a question with invented personal data and its trace in Langfuse in `t2-setup`'s artefact `platform-evidence` |
| PII detection and the RAG agent hold their baselines on every pull request | [pii-eval.txt](docs/evidence/evals/pii-eval.txt), [rag-eval.txt](docs/evidence/evals/rag-eval.txt), the required check `ci` |
| A run that suddenly tries a new host raises a drift alert | `t2-setup`'s provoked drift; Alertmanager's shot and the alert's labels in its artefact `platform-evidence` |
| Every AMP image published to GHCR is scanned, signed keyless by this repository's workflow on `main` and carries an SBOM and provenance; pull requests and forks publish nothing | [`images`](.github/workflows/images.yml): Grype gates the push, and its `verify` job checks each signature against that exact workflow identity ([published images](docs/setup.md#published-images)) |
| Real Claude Code works in a microVM through the whole model path with a short-lived federated token | [CI evidence](docs/ci-evidence.md): runs once the maintainer has set up its federation; its mock path ran end to end ([mock-run.json](docs/evidence/ci-evidence/mock-run.json)) |

All evidence, block by block, with what renders it and what only the maintainer can record: [docs/evidence/README.md](docs/evidence/README.md).

## Set it up

You need no API key and no account. Supported: Windows 11 with WSL2, and native Linux on x86_64. macOS is not supported.

**Machine.** `./setup` checks cores, RAM and free disk before it installs anything, and stops below the minimum for lite mode (6 cores, 24 GB RAM, 60 GB free under `/var/lib`); full mode wants 8 cores, 32 GB (24 GB given to WSL2) and 150 GB. These are the spec's proposals, not yet measured. On a smaller machine `--allow-undersized` continues with a warning, as CI's 4-core, 16 GB runners do.

**Time.** On a GitHub-hosted runner `./setup` takes about 5 minutes in lite mode with monitoring and about 7 in full mode, image builds included. A fresh machine also downloads k3s, the base images and the monitoring stack (about 1.6 GB for monitoring alone) and builds AMP's images on its own CPU. The goal is under an hour from a fresh machine to a green `./setup`; that dry run on a fresh machine is still to be done.

### Windows 11 with WSL2

In PowerShell:

```powershell
wsl --install -d Ubuntu-24.04
```

In `%UserProfile%\.wslconfig` on Windows (memory and processors for full mode; `nestedVirtualization` gives WSL2 `/dev/kvm`):

```ini
[wsl2]
memory=24GB
processors=8
nestedVirtualization=true
```

In Ubuntu, `/etc/wsl.conf` (k3s needs systemd):

```ini
[boot]
systemd=true
```

Then `wsl --shutdown` in PowerShell, start Ubuntu again, and continue as on Linux. Without nested virtualization, or on a CPU without it, `./setup` offers lite mode only and says why.

### Linux, and Ubuntu in WSL2

1. **Docker Engine** with a running daemon and your user in the `docker` group ([install](https://docs.docker.com/engine/install/)): `./setup` builds AMP's images with it. CI runs `./setup` with Docker Engine; Docker Desktop's WSL integration is untested.
2. **KVM, for full mode:** your user in the `kvm` group (`sudo usermod -aG kvm "$USER"`, then log in again; on WSL2 `wsl --shutdown`).
3. **Node.js 22 with npm, for lite mode:** it runs the container backend's Worker under `wrangler dev`.
4. `curl`, `tar`, `gzip`, `git` and `sudo`. `./setup` names anything missing before it installs anything.

```sh
git clone https://github.com/pmkDev/agent-microbox-platform.git
cd agent-microbox-platform
./setup
```

`./setup` asks for the mode (full when KVM works), installs k3s, builds and imports the images, applies the platform with one `helmfile apply`, and verifies it: the PII round trip, an alert test, and runs of the scenarios through the sandbox service. After each step it says what now runs and how to look at it; a second run repairs and changes nothing. It ends with `setup: N step(s) done` and how to reach the platform. Options:

```sh
./setup --mode lite              # containers instead of microVMs (no KVM needed)
./setup --no-monitoring          # without Langfuse, Prometheus, Grafana and Alertmanager
./setup --upstream ollama        # Ollama on an NVIDIA GPU as the model upstream
./setup --allow-undersized       # below the minimum machine size, with a warning
./setup --help
```

Every step, the charts and the network: [docs/setup.md](docs/setup.md). Everything goes again with `./teardown`.

### Verify AMP's images

`./setup` builds AMP's images from your checkout and pulls none of them. The same images, built from `main`, are published to GHCR as `ghcr.io/pmkdev/amp-<name>` (key-proxy, forwarder, mock-model, pii-service, sandbox-service, exporter, rag-agent, cli, microvm-runner, sandbox-image), signed keyless with cosign by [`images.yml`](.github/workflows/images.yml) on `main`, with SPDX SBOM and SLSA provenance attestations. Verify one by digest:

```sh
cosign verify ghcr.io/pmkdev/amp-key-proxy@sha256:<digest> --certificate-identity https://github.com/pmkDev/agent-microbox-platform/.github/workflows/images.yml@refs/heads/main --certificate-oidc-issuer https://token.actions.githubusercontent.com
gh attestation verify oci://ghcr.io/pmkdev/amp-key-proxy@sha256:<digest> --repo pmkDev/agent-microbox-platform --signer-workflow pmkDev/agent-microbox-platform/.github/workflows/images.yml --source-ref refs/heads/main
```

The digests of each publish are in the `images` run's summary and its artefact `image-digests`; the tag `sha-<commit>` names one commit's image. More in [docs/setup.md](docs/setup.md#published-images).

## Try it

The platform listens on nothing outside the cluster: reach it through port-forwards with the kubeconfig `./setup` made. The scenarios run through the sandbox service with the `amp` CLI, which needs [uv](https://docs.astral.sh/uv/):

```sh
uv sync --locked --all-packages
export KUBECONFIG=~/.local/state/amp/kubeconfig
k3s kubectl port-forward --namespace amp svc/amp-sandbox-service 8080 &
uv run --locked amp run forbidden-host   # (a) a malicious agent tries to send the workspace out
uv run --locked amp run key-hunt         # (b) it hunts for the model key and finds only the dummy
uv run --locked amp run coding-task      # (d) a task through the model path, a patch back
uv run --locked amp runs
```

The RAG agent, through the PII service, on the invented corpus; it answers with citations to posting ids, or refuses:

```sh
k3s kubectl port-forward --namespace amp svc/amp-rag-agent 8081:8080 &
curl -s localhost:8081/ask -d '{"session": "readme", "question": "Wie hoch ist das Gehalt für die Stelle Projektleiter:in Tiefbau (m/w/d) bei Kranichsand Logistik AG in Ostwaldenau?"}'
```

Monitoring, when it is on: Grafana on port 3001 (user `admin`) and Langfuse on 3000 (user `admin@amp.localhost`), with the passwords `./setup` generated:

```sh
k3s kubectl port-forward --namespace amp-monitoring svc/amp-grafana 3001:80 &
k3s kubectl port-forward --namespace amp-monitoring svc/amp-langfuse-web 3000:3000 &
k3s kubectl get secret --namespace amp-monitoring amp-grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
k3s kubectl get secret --namespace amp-monitoring amp-langfuse -o jsonpath='{.data.admin-password}' | base64 -d
```

The kill switch: the key proxy refuses every model call and the sandbox service ends every run, until it is released:

```sh
uv run --locked amp kill --kubectl "k3s kubectl"
uv run --locked amp kill --release --kubectl "k3s kubectl"
```

Alerts go to Slack with `AMP_SLACK_WEBHOOK_URL=<incoming webhook URL> ./setup`; without it they stay in Alertmanager.

## Evals

Two layers ([docs/evals.md](docs/evals.md)). On every pull request a required check runs the PII detector over the invented corpus (recall and precision per entity type and language) and the RAG agent on the mock model (retrieval, citation validity, refusals) against committed baselines. Weekly, the RAG agent runs on Claude Haiku 5.5, judged by Claude Sonnet 5.5, with a short-lived federated token and a $1 ceiling per run; a drop below its baseline opens an issue and posts to Slack. Its baseline is measured by the maintainer's first run. Locally:

```sh
uv run --locked amp-pii-models install   # the pinned spaCy models
uv run --locked amp eval pii
uv run --locked amp eval rag
```

## Live demo

<!-- LIVE DEMO SLOT: the maintainer adds the demo's URL and one public Langfuse trace of a fixed
scenario here once it is deployed (docs/live-demo.md). -->
> **Live demo:** not deployed yet. Its URL and a public trace of a fixed scenario are linked here once the maintainer has deployed it.

A public demo of lite mode on Cloudflare: four fixed scenarios started by buttons, (a) forbidden host, (b) key hunt, (c) your text through the PII service and Claude Haiku 5.5, (d) a coding task. **It runs containers, not microVMs.** Per-visitor limits behind Turnstile, at most two sandboxes at once, a $1 daily model budget and a kill switch that trips itself; scenario (c) stores none of your text. It is deployed from CI only ([docs/live-demo.md](docs/live-demo.md)). Its page, rendered with the node tests' fakes behind it (not the deployed demo):

![The live demo's page, a seeded render with test fakes behind it](docs/evidence/live-demo/page.png)

## Evidence

Each building block ships its evidence as code: VHS tapes, Playwright scripts, event files and eval reports, re-rendered by scripts rather than re-filmed ([docs/evidence/README.md](docs/evidence/README.md)). Real-Claude evidence of full mode comes from CI, never from a developer machine ([docs/ci-evidence.md](docs/ci-evidence.md)).

```sh
uv run --locked amp evidence list                    # every block's evidence and what it needs
uv run --locked amp evidence render evals live-demo  # re-render what this machine can
```

## Limits

AMP states what it does not protect against ([docs/limits.md](docs/limits.md)). In short:

- **Lite mode and the live demo run containers, which isolate less than microVMs.** Containers share the host kernel; locally they also depend on host firewall rules ([lite mode limits](docs/limits.md#lite-mode-limits), [live demo limits](docs/limits.md#live-demo-limits)).
- **PII detection is never complete.** It is measured by the PII eval, not perfect; images and non-text documents are refused, not scanned; the live demo's coding scenario does not pass the PII service ([PII limits](docs/limits.md#pii-limits), [live demo limits](docs/limits.md#live-demo-limits)).
- **No behavioral drift alerts while your machine is off**, and none for a scenario before it has run 21 times ([monitoring limits](docs/limits.md#monitoring-limits)). Quality drift is watched by the weekly eval in CI.
- **Local models are weaker than Claude.** The Ollama upstream runs `gpt-oss:20b` and is proven only on the maintainer's machine, not in CI ([Ollama limits](docs/limits.md#ollama-limits)).
- **A new pod is unfiltered for a few seconds** before k3s programs its NetworkPolicy; microVM run pods wait for it with a policy gate, other pods do not ([network limits](docs/limits.md#network-limits)).
- **Accepted deviations from the spec:** the live demo's deploy credential is a scoped Cloudflare token that lives up to 90 days, not a short-lived one ([ADR-0010](docs/adr/0010-live-demo-deploy-credential.md)); microVM run pods may open HTTPS to public addresses so that microbox can fetch and verify the agent image, so their NetworkPolicy is no second wall towards public HTTPS hosts ([ADR-0012](docs/adr/0012-microvm-run-pods-fetch-their-image.md)).
- **Open in agent-microbox:** under AMP's profile a connection to a blocked address literal is refused but leaves no denial event ([agent-microbox#34](https://github.com/pmkDev/agent-microbox/issues/34)); microbox cannot yet verify the agent image offline, the reason for ADR-0012 ([agent-microbox#35](https://github.com/pmkDev/agent-microbox/issues/35)).
- **Real Claude in full mode is unobserved until the maintainer's first CI evidence run**; its mock path has run end to end ([CI evidence limits](docs/limits.md#ci-evidence-limits)).
- **The machine minimums and the one-hour setup are not yet measured on a fresh machine.**

## Documentation

- [Spec](docs/spec/)
- [Setup and teardown](docs/setup.md)
- [Limits](docs/limits.md)
- [Evidence](docs/evidence/README.md) and the [demo video script](docs/showcase/demo-video-script.md)
- [Evals](docs/evals.md)
- [Sandbox service](docs/sandbox-service.md), [microVM backend](docs/microvm-backend.md), [container backend](docs/container-backend.md)
- [Live demo](docs/live-demo.md)
- [CI evidence: real Claude in full mode](docs/ci-evidence.md)
- [Decision records](docs/adr/)
- [Instructions for coding agents](AGENTS.md)

## About the name

AMP stands for Agent Microbox Platform. It is an independent personal project. It is not affiliated with Microbox GmbH, and it is not related to the Amp coding agent.

## License

Apache-2.0, see [LICENSE](LICENSE).
