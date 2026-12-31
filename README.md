# AMP: Agent Microbox Platform

AMP is a self-hosted AI platform you set up with one command: a RAG agent with evals, tracing and PII redaction, and coding agents in microVMs with deny-by-default egress, where no agent ever holds a real model key.

[![ci](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/ci.yml)
[![t2-setup](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-setup.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-setup.yml)
[![t2-microvm-backend](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-microvm-backend.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/t2-microvm-backend.yml)
[![evidence](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/evidence.yml/badge.svg)](https://github.com/pmkDev/agent-microbox-platform/actions/workflows/evidence.yml)

<!-- VIDEO SLOT: the maintainer attaches the 60 to 90 second demo video here, recorded with OBS
from docs/showcase/demo-video-script.md and uploaded as a README attachment (not committed). -->

AMP is built on [agent-microbox](https://github.com/pmkDev/agent-microbox), which runs one coding agent per task inside a microVM with the box as the only security boundary. AMP adds what running AI features in production needs around it, and every claim below links to a test, an eval or a recorded piece of evidence.

## Status

December 2026: a personal project in active development, not used in production.

- **Works today** ([proof](#what-it-shows-and-the-proof)): the one-command setup, coding agents in microVMs, the RAG agent, PII redaction, evals, monitoring and a [live demo](https://amp-live-demo.philippkoulen.workers.dev) (containers, not microVMs). An agent also works on a repository of your own with [Python, Rust or Node](docs/repository-config.md), and the platform runs the repository's checks on the patch in a second box, or in lite mode in a second container. Real Claude Code has worked in both modes.
- **Still open** in [repository runs](https://github.com/pmkDev/agent-microbox-platform/issues/47): [caching](https://github.com/pmkDev/agent-microbox-platform/issues/63) the box image and the toolchains, which every run in full mode still downloads again. The packages of lockfiles are kept between runs.
- **Built on AMP:** the [Agent Microbox Factory](https://github.com/pmkDev/agent-microbox-factory), a separate repository in development. A label on GitHub starts its two factories: one reviews pull requests, one fixes bugs. Together they have fixed and reviewed [one real bug of AMP](https://github.com/pmkDev/agent-microbox-factory/blob/main/docs/acceptance.md) with real Claude, merged as [PR #231](https://github.com/pmkDev/agent-microbox-platform/pull/231).

## Highlights

- **No agent ever holds a real key.** Every model call goes through a PII service, which pseudonymizes personal data, and a key proxy, the only component that uses a model credential. Agents see only `dummy-secret-0000`, and so does a developer machine unless you switch on [real Claude](#which-model-answers), whose credential only the key proxy uses.
- **Agents run in microVMs with deny-by-default egress.** A malicious agent that tries to send the workspace out or hunts for the key is stopped, and the platform records the attempt.
- **A patch comes back tested.** A repository names its toolchains, lockfiles and checks in [`.amp.toml`](docs/repository-config.md). The agent works with them offline, and a second sandbox without model or network runs the checks on its patch.
- **You see what an agent did.** Every run has a [log](docs/run-interface.md#the-run-log) of its model calls and tool calls, in full mode also of the programs it started, and its tokens with their estimated cost.
- **One command from a fresh machine.** `./setup` installs k3s, builds the images, deploys the platform and verifies it end to end; a second run changes nothing.
- **Quality is measured, not assumed.** A PII eval and a RAG eval gate every pull request; a weekly eval on real Claude, which runs once the maintainer approves it, and behavioral drift alerts watch what the gate cannot.
- **Supply chain you can verify.** Every published image is scanned, signed keyless, and carries an SBOM and build provenance.

## Architecture

```mermaid
flowchart LR
  subgraph machine["Your machine: Windows 11 with WSL2, or x86_64 Linux"]
    subgraph k3s["k3s, single node, installed by ./setup"]
      subgraph runpod["Run pod: a Kubernetes Job of its own, full mode"]
        box["agent in an agent-microbox microVM<br>holds only dummy-secret-0000"]
        fwd["forwarder<br>adds the run identity"]
        box -- "loopback, the box's only way out" --> fwd
      end
      sandbox["sandbox service<br>POST /v1/runs"]
      rag["RAG agent<br>invented corpus, pgvector"]
      pii["PII service<br>pseudonymize, re-identify"]
      keyproxy["key proxy<br>the only user of a model credential"]
      mock["mock model<br>default upstream"]
      exporter["exporter<br>run events to metrics"]
      monitoring["Langfuse, Prometheus,<br>Grafana, Alertmanager"]
      sandbox -- "starts" --> runpod
      fwd --> pii
      rag --> pii
      sandbox -. "fetches the run logs" .-> pii
      pii --> keyproxy
      keyproxy --> mock
      exporter -. "reads the stored runs" .-> sandbox
      exporter --> monitoring
      rag -. "pseudonymized traces" .-> monitoring
      pii -. "pseudonymized traces of runs" .-> monitoring
    end
    lite["lite mode: wrangler dev<br>one container per run,<br>a second for its checks"]
    ollama["Ollama on an NVIDIA GPU<br>optional upstream"]
    sandbox -. "lite mode, instead of microVMs" .-> lite
    lite -- "model calls, as a forwarder" --> pii
    keyproxy -. "optional" .-> ollama
  end
  claude["Claude API<br>from CI and the live demo,<br>locally only when switched on"]
  slack["Slack"]
  keyproxy -. "optional: short-lived token<br>or your own API key" .-> claude
  monitoring --> slack
```

- **Full mode** (KVM present): each run is a Kubernetes Job whose pod runs agent-microbox with the forwarder ([microVM backend](docs/microvm-backend.md)); the repository's [checks](docs/repository-config.md#checks) run in a second one, and a pod of its own downloads the packages of its [lockfiles](docs/repository-config.md#lockfiles) before the run. Model calls pass the PII service and the key proxy; on your machine the credential is a dummy and the upstream is a deterministic mock model, or Ollama on your GPU, unless you switch on real Claude ([ADR-0002](docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md), [ADR-0006](docs/adr/0006-no-real-credential-on-developer-machine.md)).
- **Lite mode** (no KVM): the same platform, but runs are containers through the Cloudflare Sandbox SDK under `wrangler dev`, and their model calls take the same path ([container backend](docs/container-backend.md), [ADR-0014](docs/adr/0014-lite-mode-worker-calls-the-pii-service.md)). **Containers share the host kernel and isolate less than microVMs.**

## What it shows, and the proof

| Claim | Proof |
|---|---|
| `./setup` installs and verifies the platform in one pass, and a second run changes nothing | [`t2-setup`](.github/workflows/t2-setup.yml) and [`t2-microvm-backend`](.github/workflows/t2-microvm-backend.yml) on `main` and on every pull request that changes more than text and images |
| A malicious agent in a microVM cannot reach a forbidden host and finds only a dummy key | scenarios (a) and (b) in [docs/evidence/microvm-backend/](docs/evidence/microvm-backend/); the contract suite on a KVM runner ([t2-kvm-runner.json](docs/evidence/microvm-backend/t2-kvm-runner.json)) |
| The model sees pseudonyms, the caller gets clear text back | [smoke-pii-round-trip.json](docs/evidence/setup/smoke-pii-round-trip.json); a traced question, checked in [`t2-setup`](.github/workflows/t2-setup.yml) |
| PII detection and the RAG agent hold their baselines on every pull request | [pii-eval.txt](docs/evidence/evals/pii-eval.txt), [rag-eval.txt](docs/evidence/evals/rag-eval.txt), the required check `ci` |
| A run that suddenly tries a new host raises a drift alert | the drift that `t2-setup` provokes in every run |
| Every published image is scanned, signed by this repository's workflow on `main`, with SBOM and provenance | [`images`](.github/workflows/images.yml) and its `verify` job ([published images](docs/setup.md#published-images)) |
| Real Claude Code works in a microVM through the whole model path with a short-lived federated token | [CI evidence](docs/ci-evidence.md) ([Claude run](docs/evidence/ci-evidence/claude-run.json), [mock run](docs/evidence/ci-evidence/mock-run.json)) |
| Real Claude Code works in lite mode too | one run by hand on 2026-12-30, on the maintainer's machine and not in CI ([record](https://github.com/pmkDev/agent-microbox-platform/issues/65#issuecomment-8215820119)); in CI the same Claude Code runs with a scripted model ([container backend](docs/container-backend.md#claude-code)) |
| AMP solves a real ticket of its own repository: the ticket goes in, a patch that passes the repository's seven checks comes out | [one run](docs/evidence/own-repository/README.md) on the maintainer's machine, not in CI, on 2026-12-26 (AMP `3119a86`, `claude-sonnet-5-5`); merged as [PR #129](https://github.com/pmkDev/agent-microbox-platform/pull/129) after [fixes from the review](docs/own-repository.md#what-did-not-work). [Repeat it](docs/own-repository.md#the-proof-run) |

All evidence, block by block: [docs/evidence/README.md](docs/evidence/README.md).

## Set it up

You need no API key and no account, but either Windows 11 with WSL2 or x86_64 Linux, with Docker Engine and [uv](https://docs.astral.sh/uv/) for the `amp` command, and:

| | Full mode: microVMs | Lite mode: containers |
|---|---|---|
| **Machine** | 8 cores, 32 GB of RAM (on Windows 24 GB of it given to WSL2), 150 GB of free disk | 6 cores, 24 GB of RAM (on Windows more, with 24 GB of it given to WSL2), 60 GB of free disk |
| **Also** | KVM and [AppArmor](docs/setup.md#apparmor-in-wsl2) | Node.js 22 with npm |

The sizes are proposals and [not measured yet](https://github.com/pmkDev/agent-microbox-platform/issues/197). Below those of lite mode `./setup` stops, unless you pass `--allow-undersized`. Without KVM or AppArmor it offers lite mode only. macOS is not supported.

```sh
git clone https://github.com/pmkDev/agent-microbox-platform.git
cd agent-microbox-platform
./setup
```

`./setup` is a guided wizard: it checks the machine and every prerequisite before it installs anything and names what is missing, asks for the mode (full when KVM and AppArmor work), installs k3s, builds and imports the images, applies the platform with one `helmfile apply`, and verifies it with the PII round trip, an alert test and a run of every scenario. After each step it says what now runs and how to look at it, and it ends with how to reach the platform. `./teardown` removes everything again. To update, switch back to the mock model if real Claude is on, wait until no run is going on, and run `./setup` again from a newer checkout ([what to know first](docs/setup.md#updating-an-installation)).

```sh
./setup --mode lite              # containers instead of microVMs (no KVM needed)
./setup --no-monitoring          # without Langfuse, Prometheus, Grafana and Alertmanager
./setup --upstream ollama        # Ollama on an NVIDIA GPU as the model upstream
./setup --help
```

Timings, the prerequisites on Linux and every step: [docs/setup.md](docs/setup.md#before-you-start).

### Windows 11 with WSL2

Install Ubuntu 24.04 in WSL2, enable systemd and nested virtualization (for `/dev/kvm`), turn on AppArmor for full mode, then continue as on Linux. Step by step: [docs/setup.md](docs/setup.md#windows-11-with-wsl2).

### Which model answers

The mock model, until you switch. There are three ways, and `deploy/upstream.sh` names the active one:

| | Mock model (default) | Real Claude without a stored key | Real Claude with your own API key |
|---|---|---|---|
| **For** | trying AMP: everything runs, the answers are scripted | using real Claude regularly | seeing a real agent quickly |
| **You need** | nothing | the admin role in an Anthropic organization, about ten minutes once | an [API key](https://platform.claude.com/settings/keys) |
| **Cost** | none | every run costs money | every run costs money |
| **Switch on** | `deploy/upstream.sh mock` | `deploy/upstream.sh claude` | `deploy/upstream.sh claude-key`, which asks for the key |
| **Real credential on your machine** | none | a token valid for 20 minutes at most, in memory only | **the key itself, on disk in the cluster, valid until you delete it: the less secure way** |
| **Switching back** (`deploy/upstream.sh mock`) | | removes the token | removes the key from the cluster; delete it at Anthropic too if you do not need it any more |

In all three only the key proxy uses the credential; agents see a dummy. The login of a Claude subscription does not work here, and the way with your own API key has [not been tried with a real key yet](docs/real-claude.md#what-is-proven). The steps, what to do when a switch fails, and what has been tried with a real account so far: [docs/real-claude.md](docs/real-claude.md).

## Try it

The platform listens on nothing outside the cluster; reach it through port-forwards with the kubeconfig `./setup` made. The scenarios run through the sandbox service with the `amp` CLI:

```sh
uv sync --locked --all-packages
export KUBECONFIG=~/.local/state/amp/kubeconfig
k3s kubectl port-forward --namespace amp svc/amp-sandbox-service 8080 &
uv run --locked amp run forbidden-host   # (a) a malicious agent tries to send the workspace out
uv run --locked amp run key-hunt         # (b) it hunts for the model key and finds only the dummy
uv run --locked amp run coding-task      # (d) a task through the model path, a patch back
uv run --locked amp runs                  # --status succeeded: only those; --json: for scripts
uv run --locked amp follow RUN_ID        # what the agent asked for and got, live or afterwards
```

Give a task to a repository of your own. Its last commit, or the one `--base` names, is handed over to the platform without the history, and the patch is among the run's outputs; nothing goes to GitHub. The `scripted` agent runs the task as a shell script, so this works with the mock model:

```sh
uv run --locked amp run --agent scripted --repository ~/src/my-project --task 'ls -R > listing.txt'
```

Before an agent works on your repository, commit an `.amp.toml` to it, so that the agent can build and test and the platform checks its patch ([all options](docs/repository-config.md)):

```toml
lockfiles = ["uv.lock"]

[toolchains]
python = "3.13.18"

[checks]
tests = "python3 -m pytest"
```

This one is for a Python project whose committed `uv.lock` includes pytest. Your own package is not installed in the box: if its code is under `src/`, write `tests = "PYTHONPATH=src python3 -m pytest"` ([why](docs/limits.md#package-limits)). Each toolchain comes in [one exact version](docs/repository-config.md#toolchains); another one ends the run.

With [real Claude](#which-model-answers) switched on, an agent does the work, and the run costs money: `claude-code` uses Haiku 5.5, `claude-implementing` Sonnet 5.6 and `claude-judging` Opus 5.6.

```sh
uv run --locked amp run --agent claude-implementing --repository ~/src/my-project --task 'Fix the failing test in tests/test_price.py'
```

Put the patch on a new local branch, to review it and open the pull request yourself. A patch whose checks failed needs `--accept-failed-checks`. Your current branch, index and files stay as they are:

```sh
uv run --locked amp branch RUN_ID --repository ~/src/my-project   # makes the branch amp/RUN_ID
git -C ~/src/my-project show --no-textconv amp/RUN_ID             # read it before you check it out
```

Ask the RAG agent about the invented job postings; it answers with citations, or refuses. It answers programs, [not web pages](packages/amp-rag-agent/README.md#who-may-call-it):

```sh
k3s kubectl port-forward --namespace amp svc/amp-rag-agent 8081:8080 &
curl -s localhost:8081/ask -H 'Content-Type: application/json' -d '{"session": "readme", "question": "Wie hoch ist das Gehalt für die Stelle Projektleiter:in Tiefbau (m/w/d) bei Kranichsand Logistik AG in Ostwaldenau?"}'
```

A run has 30 minutes unless you give it up to 60 (`amp run --time-limit 60`). Stop one run; it keeps its log, and the others go on:

```sh
uv run --locked amp stop RUN_ID
```

Stop every model call and every run at once, and release it again:

```sh
uv run --locked amp kill --kubectl "k3s kubectl"
uv run --locked amp kill --release --kubectl "k3s kubectl"
```

Grafana, Langfuse and alerts to Slack: [docs/setup.md](docs/setup.md#reaching-the-monitoring).

## Evals

On every pull request a required check runs the PII detector over the invented corpus and the RAG agent on the mock model against committed baselines. Weekly, once the maintainer approves the run, the RAG agent runs on Claude Haiku 5.5, judged by Claude Sonnet 5.5, with a short-lived federated token and a $1 ceiling per run; a drop below its baseline opens an issue and posts to Slack ([docs/evals.md](docs/evals.md)).

```sh
uv run --locked amp-pii-models install   # the pinned spaCy models
uv run --locked amp eval pii
uv run --locked amp eval rag
```

## Live demo

<!-- LIVE DEMO SLOT: the maintainer adds one public Langfuse trace of a fixed scenario here
(docs/live-demo.md). -->
**[Try the live demo](https://amp-live-demo.philippkoulen.workers.dev)**: lite mode on Cloudflare, with four fixed scenarios behind buttons: (a) forbidden host, (b) key hunt, (c) your text through the PII service and Claude Haiku 5.5, (d) a coding task. It runs containers, not microVMs, behind Turnstile, per-visitor limits, a $1 daily model budget and a kill switch that trips itself ([docs/live-demo.md](docs/live-demo.md)).

![The live demo's page, rendered with the tests' fakes behind it](docs/evidence/live-demo/page.png)

## Evidence

Each building block ships its evidence as code (VHS tapes, Playwright scripts, event files and eval reports), re-rendered by scripts rather than re-filmed. Real-Claude evidence of full mode comes from CI, not from a developer machine ([docs/evidence/README.md](docs/evidence/README.md)), except for one run on AMP's own repository ([ADR-0006](docs/adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-26-the-evidence-of-one-run-from-the-maintainers-machine)).

```sh
uv run --locked amp evidence list                    # every block's evidence and what it needs
uv run --locked amp evidence render evals live-demo  # re-render what this machine can
```

## Limits

AMP states what it does not protect against ([docs/limits.md](docs/limits.md)). In short:

- **Lite mode and the live demo run containers, which isolate less than microVMs**, and locally depend on host firewall rules.
- **PII detection is never complete.** It is measured by the PII eval; images and non-text documents are refused, not scanned.
- **No behavioral drift alerts while your machine is off**, and none for a scenario before it has run 21 times; quality drift is watched by the weekly eval in CI.
- **Local models are weaker than Claude.** The Ollama upstream runs `gpt-oss:20b`.
- **Accepted deviations:** the live demo deploys with a scoped Cloudflare token that lives up to 90 days ([ADR-0010](docs/adr/0010-live-demo-deploy-credential.md)); microVM run pods may open HTTPS to public addresses so that microbox can fetch and verify the agent image ([ADR-0012](docs/adr/0012-microvm-run-pods-fetch-their-image.md)).
- **Waiting for a newer agent-microbox** ([#223](https://github.com/pmkDev/agent-microbox-platform/issues/223)): AMP pins v0.3.0. There a blocked connection to an address literal leaves no denial event ([#34](https://github.com/pmkDev/agent-microbox/issues/34)), and a box cannot start from an image that was verified before, without network ([#35](https://github.com/pmkDev/agent-microbox/issues/35)). v0.4.0 starts a box from an already verified image without network. It also reports a blocked connection to an address over TLS on port 443, but not over plain HTTP.

## How this was built

AMP is a personal project, designed and decided by its maintainer and implemented with [Claude Code](https://claude.com/claude-code) as the coding agent:

1. **Requirements:** a structured interview between the maintainer and Claude became the [spec](docs/spec/amp.md), split into [tickets](https://github.com/pmkDev/agent-microbox-platform/issues?q=is%3Aissue) with acceptance criteria.
2. **Implementation:** one agent per ticket, test-first, under the rules in [AGENTS.md](AGENTS.md); every ticket went through CI and a review before it joined the integration branch, and the whole branch through a final review against the coding standards and the spec ([PR #25](https://github.com/pmkDev/agent-microbox-platform/pull/25)).
3. **Decisions:** whatever the spec left open went back to the maintainer, and each answer is an [ADR](docs/adr/). Cloud accounts and credentials stay with the maintainer, and only the maintainer's account and Renovate can merge to `main`; commits made by the agent say so in a `Co-Authored-By` trailer.

**Why one pull request is so large:** the first version reached `main` in one step, through PR #25, with about 65,000 added lines. Its path is still there: the tickets it closes, and its commits, where most tickets were merged into the integration branch one by one. New features no longer work that way: each ticket gets its own pull request against `main` ([rules](AGENTS.md#work-packages)).

## Documentation

[Spec](docs/spec/) · [Setup](docs/setup.md) · [Limits](docs/limits.md) · [Evidence](docs/evidence/README.md) · [Evals](docs/evals.md) · [microVM backend](docs/microvm-backend.md) · [Container backend](docs/container-backend.md) · [Sandbox service](docs/sandbox-service.md) · [Run interface](docs/run-interface.md) · [Repository config](docs/repository-config.md) · [AMP on AMP](docs/own-repository.md) · [Live demo](docs/live-demo.md) · [CI evidence](docs/ci-evidence.md) · [Real Claude](docs/real-claude.md) · [Decisions](docs/adr/) · [Glossary](GLOSSARY.md) · [Regulated companies](docs/regulated-companies.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

## License

Apache-2.0, see [LICENSE](LICENSE). AMP stands for Agent Microbox Platform; it is an independent personal project, not affiliated with Microbox GmbH and not related to the Amp coding agent.
