# Spec: AMP, the Agent Microbox Platform

Status: draft
Date: 2026-12-19
Revised: 2026-12-20 after the review of the integration branch: `POST /runs` takes an optional `scenario`; run outputs are stored on a volume the exporter reads read-only, not in MinIO (MinIO exists only with monitoring, for Langfuse); the PII service refuses image and non-text document blocks unless explicitly configured; behavioral drift baselines are computed by the exporter ([ADR-0007](../adr/0007-drift-split-by-data-location.md)); the PII service's internal `/amp/v1/pseudonymize` for the RAG agent's traces ([ADR-0002](../adr/0002-model-path-forwarder-pii-service-key-proxy.md)).

The design comes from the grilling session of 2026-12-19 with the maintainer. It builds on [agent-microbox](https://github.com/pmkDev/agent-microbox): its `SECURITY_INVARIANTS.md`, ADR-0001 to ADR-0011 and its spec `docs/spec/poc.md`. Terms are as in [GLOSSARY.md](../../GLOSSARY.md), and agent-microbox terms keep their meaning.

## Problem Statement

I want to run AI features the way they have to run in production: an LLM-backed agent that answers questions from documents, and coding agents that act autonomously. Each needs to be measured, traced, protected against leaking personal data, kept away from real credentials, and watched for drift. Today I can show none of that end to end:

- agent-microbox isolates one coding agent per task in a microVM, but it is a one-shot CLI. It has no service around it, no model path I control, no PII handling, no tracing, no evals and no monitoring.
- Running AI features usually means sending raw personal data to a model provider. It also means trusting real API keys to every process that calls the model, and finding out about quality regressions or abuse only after the fact.
- Public demos of agent platforms are either videos that prove nothing or free-form endpoints that invite abuse and unbounded cost.
- Anyone who wants to verify such claims has to trust screenshots, because nothing can be reproduced on their own machine in reasonable time.

I need a platform that a stranger can set up on their own computer with one command in under an hour, and that shows the same things the videos in its README show. Every security and quality claim must be backed by an automated test, a measured eval or a recorded piece of evidence.

## Solution

AMP is a self-hosted AI platform on a single-node k3s cluster. `./setup` installs and verifies it in one idempotent pass, and `./teardown` removes it. It runs in two modes that differ only in the sandbox backend:

- **Full mode** (KVM present): coding agents run in agent-microbox boxes (microVMs) inside Kubernetes Jobs.
- **Lite mode** (no KVM): coding agents run in containers through the Cloudflare Sandbox SDK. Locally that is `wrangler dev`, and for the public live demo it is Cloudflare. The README says plainly that containers isolate less than microVMs.

Every model call, from the RAG agent or from a coding agent in a box, takes the same path:

1. A boxed agent first reaches the **forwarder** next to it in its pod on loopback. The forwarder attaches the run identity.
2. The **PII service** pseudonymizes personal data, giving stable pseudonyms per session, and re-identifies the response, also while it streams.
3. The **key proxy** is the only component on this path that holds a real credential, and it reaches only the model upstream.

The upstream is a deterministic mock model (the default), an open-weights model under Ollama on a local GPU (optional), or Claude. Claude is used only where a short-lived federated credential or a Cloudflare secret exists: in CI and in the live demo, and since 2026-12-23 on the local cluster when the maintainer switches it on ([ADR-0006, amendment of 2026-12-23](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key)), since 2026-12-24 also when someone switches it on with their own API key ([amendment of 2026-12-24](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-24-ones-own-api-key-on-the-local-cluster)).

Around that path:
- The **RAG agent** answers questions about job postings from an invented corpus, with citations.
- **Evals** gate every pull request deterministically, and a weekly real-model eval measures quality against a committed baseline.
- **Langfuse** holds traces, datasets and scores, and **Prometheus, Grafana and Alertmanager** hold metrics.
- An **exporter** turns microbox events into metrics.
- Behavioral drift and quality drift each alert to Slack from where their data lives.

A public live demo on Cloudflare runs a fixed scenario catalog started by buttons. It has per-visitor limits, a daily spend cap and a kill switch.

Every building block ships its evidence as code: VHS tapes, Playwright shots, event files and eval reports, re-rendered on change. Real-Claude evidence of full mode is produced by a CI workflow, with the one exception that [ADR-0006](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-26-the-evidence-of-one-run-from-the-maintainers-machine) names.

## User Stories

### Setting up and tearing down

1. As an operator, I want to run `./setup` once on Windows 11 with WSL2 or on native x86_64 Linux, so that the whole platform is installed, configured and verified without manual steps.
2. As an operator, I want `./setup` to check KVM first, including that my user is in the `kvm` group and can open `/dev/kvm` read-write, so that I learn at once whether full mode is possible and get the exact fix if it is not (`usermod -aG kvm`, then a new login or `wsl --shutdown`).
3. As an operator without KVM, I want `./setup` to offer lite mode only and explain why, so that I can still see everything except microVMs.
4. As an operator, I want `./setup` to check CPU cores, RAM (for WSL2, the memory limit in `.wslconfig`), disk and the needed tools before installing anything, so that it never fails half-way on an undersized machine.
5. As an operator, I want `./setup` to tell me after each step what now runs and how to look at it, so that I learn the platform while it is being installed.
6. As an operator, I want a second `./setup` run to repair instead of duplicating, so that I can rerun it after any failure.
7. As an operator, I want `./setup` to install k3s and apply every chart with one `helmfile apply`, so that the deployed state is declared in one place.
8. As an operator, I want `./setup` to finish by running the scenario catalog as a smoke test and writing the results as evidence, so that I know the platform works, not just that pods are running.
9. As an operator, I want `./teardown` to remove everything `./setup` created, so that my machine is clean afterwards.
10. As an operator, I want local setup to need no real API key at all, so that I cannot leak one and a stranger can follow along without an account.
11. As an operator with an NVIDIA GPU, I want `./setup` to offer Ollama as the local model upstream, so that coding agents and the RAG agent run against a real open-weights model without any key.
12. As an operator, I want an optional `./setup --corpus job-radar` step that imports real postings from my job-radar snapshot into an ignored local folder, so that I can try the RAG agent on real data without committing any.

### Model path, credentials and identity

13. As a security reviewer, I want every model call to pass through the PII service and the key proxy, so that there is no second path to the model.
14. As a security reviewer, I want the key proxy to be the only component that ever holds a real model credential, so that one locked-down container is all I have to trust with it. (Since 2026-12-23, with real Claude on a local cluster, its pod: the token refresher beside it fetches the token, [ADR-0006](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key). Since 2026-12-24 there is a second way, one's own API key: only the key proxy uses it, but it is stored in a Secret of the cluster, which root and cluster administrators can read, [amendment of 2026-12-24](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-24-ones-own-api-key-on-the-local-cluster).)
15. As a security reviewer, I want the key proxy to drop every incoming authentication header and inject only its own credential, so that a caller can never choose which credential is used.
16. As a security reviewer, I want the key proxy to accept only the Messages API paths it needs and refuse everything else, so that it cannot be used as a general proxy.
17. As a security reviewer, I want the key proxy to reach only its configured upstream and be reachable only from the PII service, enforced by NetworkPolicies, so that a compromised neighbour cannot use it.
18. As a security reviewer, I want the key proxy and the forwarder to run as non-root, on a read-only root filesystem, in images without a shell or interpreter, so that their runtime attack surface is minimal.
19. As a security reviewer, I want the agent in a box to hold only a dummy key, so that a hijacked agent finds nothing worth stealing.
20. As a security reviewer, I want the forwarder to strip whatever credential the agent sends and authenticate to the PII service with the pod's short-lived, audience-bound service-account token, so that run identity cannot be forged from inside the box or replayed from outside the cluster.
21. As a security reviewer, I want the forwarder to attach the run id to every call, so that pseudonyms, limits, traces and costs are attributed to the run.
22. As a security reviewer, I want the box to reach the forwarder only through agent-microbox's reviewed host-service policy entry, with no hostname, IP or CIDR exception, so that the box's egress stays deny-by-default.
23. As a security reviewer, I want microbox to run in its pod as a user whose UID differs from the guest agent UID, enforced and tested, so that GHSA-f3h3-89r5-8qjq cannot occur inside AMP.
24. As a security reviewer, I want real model credentials to exist only as Kubernetes or Cloudflare secrets injected at deploy time, or as short-lived federated tokens in CI, never in the repository, on the developer machine or in WSL2. (Since 2026-12-23 with one exception, a short-lived token in the key proxy's memory: [ADR-0006, amendment of 2026-12-23](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key); since 2026-12-24 with a second one, one's own API key in a Secret of the key proxy: [amendment of 2026-12-24](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-24-ones-own-api-key-on-the-local-cluster).)
25. As a developer, I want the key proxy's upstream (mock, Ollama or Claude) to be configuration, so that the same platform runs against any of them.

### PII protection

26. As a user of the RAG agent, I want personal data in my question to be replaced with pseudonyms before it reaches the model, so that the model provider never sees it.
27. As a user, I want the answer to contain my original data again, so that pseudonymization is invisible in normal use.
28. As a developer, I want pseudonyms to be stable per session, so that the model keeps context across turns and prompt caching is not broken.
29. As a security reviewer, I want the pseudonym mapping never to leave the PII service and to expire with the session, so that a leak elsewhere cannot re-identify anyone.
30. As a security reviewer, I want PII detection in German and English across system prompt, messages and tool results, so that the data a coding agent reads in a workspace is covered too.
31. As a user of a streaming client (Claude Code), I want re-identification to work while the response streams, including when a pseudonym is split across deltas or appears inside a streamed tool-call JSON, so that streaming clients work unchanged.
32. As a developer, I want a buffered fallback (read the whole upstream stream, re-identify, then replay it as a well-formed SSE stream) behind the same contract, so that the platform works even if true streaming re-identification is not finished.
33. As a security reviewer, I want traces in Langfuse to contain only pseudonymized text plus counts per entity type, never clear text, so that observability does not become a PII store.
34. As an engineer, I want the PII detector's recall and precision per entity type and language measured on a labelled dataset, so that its limits are numbers, not claims.

### Rate limits, budget and kill switch

35. As an operator, I want limits per key, per session and per visitor as reusable middleware, so that every service enforces them the same way.
36. As an operator, I want a local kill switch that stops every run and makes the key proxy refuse all calls at once, so that I can halt the platform in seconds.
37. As the live-demo operator, I want a daily spend cap computed from token usage, so that the demo stops calling the model with a friendly message once the cap is reached.
38. As the live-demo operator, I want a kill switch flag that every demo request checks and that trips on its own after the daily cap is hit twice within 24 hours, so that runaway use stops even when I am not watching.
39. As the live-demo operator, I want a separate demo key with a low monthly spend limit set at the model provider, so that a bug in my own limits still cannot cost more than that.

### Sandbox service and backends

40. As a developer, I want to start a run with `POST /runs` (agent, workspace, base commit, task, optionally its catalog scenario), so that runs are a service, not a manual CLI call.
41. As a developer, I want each run to execute as one Kubernetes Job that is destroyed after the run, so that runs are isolated from each other and leave nothing behind.
42. As a developer, I want the sandbox service to depend only on the `SandboxBackend` interface (start, exec, collect, destroy), so that the microVM and container backends are interchangeable.
43. As a developer, I want the run's outputs (patch, event file, run summary) collected and stored, so that they can be reviewed, measured and kept as evidence.
44. As a security reviewer, I want each agent's image, profiles and secret source defined in a reviewed agent definition read from deployed configuration, never from request input, so that a caller cannot grant an agent more access.
45. As a security reviewer, I want a workspace to be unable to open hosts for its own run, so that which hosts an agent reaches stays the platform's decision (changed 2026-12-25, ticket #106: the allowlist was to come from the workspace's `.microbox.toml`, but a workspace can be anybody's repository).
46. As a developer, I want a small `amp` CLI that reaches the cluster-internal sandbox service API through a port-forward, so that I can start and inspect runs without exposing the API.
47. As a developer, I want lite mode's container backend to block every host without an outbound handler and to keep the model credential outside the sandbox: the live demo's Worker injects it, and locally the Worker hands each model call to the PII service as the run's forwarder ([ADR-0014](../adr/0014-lite-mode-worker-calls-the-pii-service.md)), so that lite mode keeps deny-by-default egress and credentials outside the sandbox.
48. As a developer, I want a contract test proving that a forbidden host is blocked in lite mode, run against local `wrangler dev` and against the deployed Worker, so that a regression like cloudflare/sandbox-sdk#844 cannot go unnoticed.

### RAG agent and corpus

49. As a user, I want to ask questions about job postings and get answers with citations to the postings they come from, so that I can check every answer.
50. As a user, I want the agent to say when the corpus does not contain the answer, instead of inventing one, so that I can trust it.
51. As an operator, I want an invented corpus of about 200 job postings in German and English, with planted PII, committed to the repo, so that setup, evals, evidence and the live demo work offline and reproducibly without publishing real job data.
52. As an engineer, I want every RAG call traced in Langfuse with retrieval, model call, tokens, latency and cost, so that I can debug and measure it.

### Evals

53. As a developer, I want a required pull-request check that runs the RAG agent against the mock model and measures retrieval recall@k and MRR, citation validity and refusal on missing answers against a committed baseline, so that regressions block the merge at no cost.
54. As a developer, I want the PII eval (recall and precision per entity type and language) in the same required check, so that detector changes are gated too.
55. As a developer, I want a real-model eval (RAG agent on Claude Haiku 5.5, judged by Claude Sonnet 5.5) weekly, on demand and on pull requests that touch prompts, models or retrieval, with a cost ceiling of $1 per run, so that quality is measured against the real model without blocking merges.
56. As a security reviewer, I want the real-model eval to authenticate with Workload Identity Federation (GitHub's OIDC token exchanged for a short-lived Anthropic token, bound to a protected environment and to `main`, or to a pull request from this repository that a required reviewer approved; ADR-0006), so that no long-lived model key is stored in CI.
57. As an engineer, I want eval results recorded as Langfuse dataset runs and as a committed baseline, so that I can compare runs over time.

### Monitoring, drift and alerts

58. As an operator, I want Langfuse for traces, datasets and scores, and Prometheus, Grafana and Alertmanager for metrics, installed by `./setup`, so that I can observe the platform locally.
59. As an operator, I want an exporter that turns stored microbox event files into metrics (denials by destination and type, first-seen hosts, run duration, exit status, secret violations), so that sandbox behaviour shows up in Grafana.
60. As an operator, I want behavioral drift (denied hosts, new hosts, run duration, PII detection rate) compared with a baseline of the last 50 runs per scenario, not calendar days, so that drift detection works on a platform that is not always on.
61. As an operator, I want quality drift detected by the weekly eval in CI, opening a GitHub issue and posting to Slack, so that quality regressions surface even while my machine is off.
62. As the live-demo operator, I want spend and kill-switch alerts from a scheduled Cloudflare Worker, so that I learn about demo problems at once.
63. As an operator, I want all alerts in one Slack channel, so that they reach my phone.

### Live demo

64. As a visitor, I want to start fixed scenarios with buttons, so that I can see the platform work without typing anything.
65. As a visitor, I want to see a malicious agent try to reach a forbidden host and get blocked, with the denial shown as an event.
66. As a visitor, I want to see a malicious agent hunt for the API key and find only a placeholder.
67. As a visitor, I want to enter a short text with personal data (at most 500 characters), see it pseudonymized, sent to the model and re-identified in the answer.
68. As a visitor, I want to see an agent solve a small coding task and hand back a patch.
69. As a visitor, I want the page to show clearly that the live demo runs containers, not microVMs, so that I am not misled about its isolation.
70. As the live-demo operator, I want per-visitor limits (scenarios (a) and (b): 10 per hour, (c): 10 per hour, (d): 3 per hour), keyed on a salted hash of the IP address and protected by Cloudflare Turnstile, so that one visitor cannot exhaust the demo.
71. As the live-demo operator, I want at most two sandboxes running at once, with further visitors queued, so that cost and load stay bounded.
72. As the live-demo operator, I want full traces for scenarios (a), (b) and (d), and metadata only (entity counts, input length, latency, cost) for scenario (c), in a separate Langfuse Cloud project, so that visitor text is never stored.

### Evidence and showcase

73. As a reader of the README, I want a one-sentence description, an architecture diagram and a 60 to 90 second demo video at the top, so that I understand the product in two minutes.
74. As a reader, I want terminal recordings, UI screenshots and eval comparisons next to each building block, so that every claim has proof.
75. As a developer, I want terminal recordings as VHS tapes and UI shots and clips as Playwright scripts in the repo, so that evidence is re-rendered after every change instead of re-filmed.
76. As a reader, I want real-Claude evidence of full mode produced by a CI workflow (k3s on a KVM runner, scenario (d) through the key proxy with federated credentials), so that the strongest claim is reproduced by CI, not just recorded once.
77. As a stranger, I want to reproduce what the videos show by following the README in under an hour on my own machine.
78. As a reader, I want the README to state the platform's limits openly (lite mode isolation, no behavioral drift alerts while the machine is off, weaker local models, PII detection is never complete).

### Supply chain

79. As a security reviewer, I want every dependency pinned (lockfiles, image digests, chart versions, Action SHAs, plain-text version pins), so that setup is reproducible.
80. As a maintainer, I want Renovate to propose updates for all of them, so that pins do not rot.
81. As a security reviewer, I want no automerge for anything in the credential path or for the microbox and `msb` pins, and a minimum release age of three days for every update, so that hijacked releases and unreviewed changes do not reach the platform.
82. As a security reviewer, I want `cargo-deny`, `pip-audit` and an image vulnerability scan as required checks, so that known vulnerabilities and disallowed licenses block merges.
83. As a security reviewer, I want every AMP image signed with keyless cosign in GitHub Actions, as agent-microbox does, so that deployed images are traceable to this repository.

## Implementation Decisions

### Repository and the contract with agent-microbox

- AMP lives in its own repository. agent-microbox stays a focused Rust CLI and is consumed as a pinned release: a signed CLI artefact, its signed images, and its compiled-in profiles.
- A change to a profile is a pull request and a release in agent-microbox; AMP then raises its pin.
- Per-agent definitions (image, profiles, secret source) are reviewed files in AMP, read from deployed configuration (a ConfigMap rendered by Helm). The sandbox service never takes them from a request. This extends agent-microbox's INV-11 one level up.
- The hosts of a run come from its agent definition's profiles only. A workspace whose `.microbox.toml` at the base commit names hooks, hosts, profiles or secrets does not run (changed 2026-12-25, ticket #106: per-workspace allowlists were to stay in that file; [ADR-0018](../adr/0018-repository-config.md#amendment-2026-12-25-a-repository-has-no-hooks-and-opens-no-hosts)).
- Prerequisites in agent-microbox, each linked as "blocked by" from the AMP ticket that needs it:
  1. Close issue #18. The waiting L3 run is approved by the maintainer.
  2. Fix GHSA-f3h3-89r5-8qjq (the agent can write `/.msb` when the host UID equals the agent UID; `/.msb/scripts` is first in the guest PATH). This blocks M5 and AMP block 1.
  3. Publish a signed `microbox` CLI artefact that AMP's Job image can embed. Needed before block 1.
  4. An ADR and policy entry for a typed host-service rule: reach `host.microsandbox.internal:<port>` with a CA scoped to that upstream. Today this exists only behind the `l2` test feature. It refines INV-10 and needs contract-test coverage, including that placeholder substitution is not used on it. Needed before blocks 5 and 6.
  5. A profile for AMP that allows only the host service, instead of the model API. Needed before blocks 5 and 6.

### Modes, platforms and machine

- Full mode and lite mode run the same k3s platform: RAG agent, PII service, key proxy, mock model, sandbox service, exporter, Langfuse, Prometheus, Grafana, Alertmanager, and Postgres with pgvector. Only the `SandboxBackend` implementation differs.
- Supported hosts: Windows 11 with WSL2, and native Linux on x86_64. macOS is not supported, and the README says so.
- Proposed minimum for full mode: 8 cores, 32 GB host RAM (24 GB for WSL2) and 150 GB free disk. For lite mode: 6 cores and 24 GB. These numbers are measured on the reference machine in block 1 and corrected before the README states them. The reference machine is the maintainer's PC: 16 cores, 96 GB RAM, a 16 GB NVIDIA GPU.
- Docker is a prerequisite for lite mode only (`wrangler dev` runs Sandbox SDK containers in it).
- M5 status: on the reference machine's WSL2, microbox's preflight passes (KVM read-write, AMD `svm` exposed, `msb` 0.8.4 installs). The L2 contract test fails on ADR-0011 under host UID 1000 (GHSA-f3h3-89r5-8qjq).

### Setup and teardown

- `./setup` and `./teardown` are bash scripts, because they must run before anything else is installed. They are checked with `shellcheck` in CI.
- `./setup` checks, in order: KVM (device present, user in `kvm`, opens read-write) and AppArmor, machine size, tools, then the mode choice. It installs k3s, applies the cluster with one `helmfile apply`, creates placeholder secrets, runs the scenario catalog as a smoke test, and writes the results under the evidence directory.
- `./setup` is idempotent: every step checks its target state first.
- The Ollama step is offered when a GPU is found. Ollama runs on the host (WSL2 or Linux), outside k3s. Ollama listens only on the k3s pod-network gateway (`cni0`), which pods reach and the LAN does not; the key proxy reaches it there, and its NetworkPolicy allows exactly that endpoint.
- In full mode, the Job pod runs microbox as a UID that differs from the guest agent UID (e.g. 10001). A test fails the deployment otherwise.
- The pod needs `/dev/kvm` through a KVM device plugin. That the container runtime's default seccomp and AppArmor profiles allow libkrun is verified in block 1. A pod with `/dev/kvm` is more powerful than a normal pod; this is recorded as an ADR.

### Components

- **Forwarder** (Rust): a container in each run's Job pod, listening on loopback.
  - It accepts the Messages API from the box, drops incoming authentication, and adds `X-Run-Id` and the pod's projected service-account token.
  - It forwards to the PII service and streams responses back unchanged.
  - Its NetworkPolicy allows egress only to the PII service.
- **PII service** (Python, Presidio and spaCy for German and English, FastAPI):
  - It pseudonymizes requests and re-identifies responses for `POST /v1/messages`, and passes `count_tokens` through after pseudonymization.
  - It authenticates callers by service-account token (from forwarders) or in-cluster identity (from the RAG agent).
  - *Revised:* it refuses media it cannot scan: image blocks and documents without a plain text source get `400 invalid_request_error`. Only an explicit `--allow-unscanned-media` (off by default, logged as a warning at startup) passes them through unscanned. Thinking blocks pass unchanged, as replayed model output.
  - *Revised:* one internal endpoint besides the Messages API, `POST /amp/v1/pseudonymize`, for the RAG agent only: its texts pseudonymized with the session's pseudonyms, for its traces; nothing goes upstream ([ADR-0002](../adr/0002-model-path-forwarder-pii-service-key-proxy.md)).
  - The pseudonym mapping lives in Redis inside the service's network boundary, keyed by session, with a TTL. Sessions are a run id for boxed agents and a chat session for the RAG agent.
  - It exposes detection counters as metrics.
  - It hosts the limits and logging middleware.
- **Streaming re-identification:** true streaming with a per-content-block hold-back buffer, which holds back any suffix that could still become a pseudonym, up to the longest pseudonym's length. It handles `text_delta` and `input_json_delta` separately. The buffered replay is the fallback, only if true streaming proves too hard. Both satisfy the same contract.
- **Key proxy** (Rust):
  - It accepts only `POST /v1/messages`, plus `count_tokens` where the upstream supports it.
  - It drops all incoming authentication and injects its credential from a mounted file that it re-reads on change, so a token refresher can rotate it.
  - It streams SSE through unchanged, and logs only status, latency, upstream and token counts.
  - Its image is distroless or `scratch`, non-root, with a read-only root filesystem.
  - NetworkPolicy: ingress only from the PII service, egress only to the configured upstream.
  - Upstreams: mock, Ollama, or Anthropic. Locally it holds only a dummy, unless the user switches on real Claude. *Revised:* then it holds a short-lived token in memory ([amendment of 2026-12-23](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key)) or the user's own API key from the Secret `amp/amp-own-api-key` ([amendment of 2026-12-24](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-24-ones-own-api-key-on-the-local-cluster)).
- **Mock model** (Python): a small deterministic Messages API server with scripted replies, including streaming and tool use. It is the default upstream locally and in CI.
- **Limits and logging middleware** (Python modules): limits per key, per session and per visitor, and structured logs with redaction. Used by the PII service and the RAG agent.
- **Local kill switch:** `amp kill` makes the key proxy refuse every call and deletes every run Job (and runs `microbox stop --all` through the backend).
- **Sandbox service** (Python):
  - API (*revised:* under a version, `/v1`, [ADR-0015](../adr/0015-versioned-run-interface.md)): `POST /runs` (agent definition name, workspace repository, base commit, task, and optionally `scenario`, the catalog scenario the run belongs to, whose drift baseline it joins) and `GET /runs/<id>`. It is cluster-internal only.
  - It creates one Kubernetes Job per run through `SandboxBackend` and collects the patch, event file and run summary into its run store, a volume the exporter mounts read-only. *Revised:* not MinIO, which exists only with monitoring, as Langfuse's store; the run store must work without it.
  - It reads agent definitions only from deployed configuration.
- **`SandboxBackend`** (start, exec, collect, destroy):
  - **microVM backend:** agent-microbox in a Job with the forwarder.
  - **container backend:** a Worker using Cloudflare Sandbox SDK 1.0 with `enableInternet: false`, one outbound handler per allowed host, and the Cloudflare CA trusted in the container image. In the live demo the outbound handler for the model plays the key proxy's role and injects the credential from a Cloudflare secret. Locally, under `wrangler dev`, it plays the forwarder's role instead: it sends each model call with the run's id and the Worker's own token to the PII service, and from there through the key proxy, like every other model call ([ADR-0014](../adr/0014-lite-mode-worker-calls-the-pii-service.md)). Both use the same Worker code.
  - Denial events in lite mode are logged by the handlers in the same schema the exporter reads.
- **Exporter** (Python, a separate service): reads stored event files and run summaries and exposes `/metrics` (denials by destination and type, first-seen hosts, run duration, exit status, secret violations). Its parser is tested against real agent-microbox event files and pins the event `schema_version` it accepts.
- **RAG agent** (Python, FastAPI, pgvector, Anthropic SDK, Langfuse SDK):
  - It answers questions over the corpus with retrieval, citations to posting ids, and refusal when the corpus has no answer.
  - Its model calls go through the PII service and key proxy, never directly.
  - Default model where Claude is the upstream: Claude Haiku 5.5.
- **`amp` CLI** (Python): `amp run <scenario>`, `amp eval <dataset>`, `amp kill`, `amp runs`. It talks to the cluster through a port-forward.

### Languages and toolchains

- New services are Python (uv, ruff, pyright, pytest).
- Exception, recorded as an ADR: components in the credential path that need no Python ecosystem (the key proxy and the forwarder) are Rust, under agent-microbox's coding standards (`unsafe` forbidden, clippy with warnings as errors). Secret values are wrapped so they never print and are wiped from memory on drop.
- agent-microbox stays Rust and is not changed by AMP except through its own pull requests.

### Corpus

- The default corpus is about 200 invented job postings in German and English, committed, with planted PII (names, emails, phone numbers, IBANs). The planted PII is labelled and doubles as the PII eval dataset.
- `./setup --corpus job-radar` imports a snapshot from job-radar's CLI into an ignored local folder. No real posting is ever committed, and no real-data result is used as public evidence except one recorded clip.

### Evals and the CI gate

- The required PR check (T1), with the mock model:
  - retrieval recall@k and MRR
  - citation validity (every cited posting id exists and supports the claim span)
  - refusal on unanswerable questions
  - PII recall and precision per entity type and language
  - each against a committed baseline with tolerances
- The real-model eval (T3) is not required.
  - It runs weekly, on manual dispatch, and on pull requests that touch prompts, models or retrieval.
  - The RAG agent runs on Claude Haiku 5.5, and the LLM judge (groundedness, answer quality) on Claude Sonnet 5.5.
  - A hard cost ceiling of $1 per run applies.
  - Results become Langfuse Cloud dataset runs in project `amp-evals` and a committed baseline.
  - A drop beyond tolerance opens or updates a GitHub issue and posts to Slack.
- The credential is Anthropic Workload Identity Federation from GitHub's OIDC token, with a federation rule bound to this repository's `main` and a protected `evals` environment. The one-time setup (service account and federation rule) is the maintainer's step.
  - Fallback if federation is blocked: a long-lived, low-limit eval key in the protected environment. The README would state this exception.

### Drift and alerts

- **Behavioral drift is local.** Per-scenario baselines over the last 50 runs (denied hosts, first-seen hosts, run duration, PII detection rate), and Alertmanager rules fire on deviation. Seeded smoke-test runs fill the baseline: `./setup` stores one run of each catalog scenario per setup run. *Revised:* the exporter computes the baselines from the stored runs and Prometheus's rules only compare ([ADR-0007](../adr/0007-drift-split-by-data-location.md)).
- **Quality drift lives in CI:** the weekly eval.
- **Live-demo alerts:** a scheduled Cloudflare Worker alerts on spend and kill-switch trips.
- **One channel: Slack**, through an incoming webhook. Alertmanager uses its native Slack receiver. GitHub Actions and the Worker post over HTTPS.
  - The webhook URL is a secret that can only post to one channel. It is kept in a GitHub `alerts` environment, a Kubernetes Secret and a Cloudflare secret, never in the repository.

### Live demo (lite mode on Cloudflare)

- Workers Paid plan. The demo Worker serves the scenario catalog page and runs the container backend.
- The PII service runs as the same image on Cloudflare Containers (`standard-1`), behind the Worker, sleeping when idle. The cold start is measured in block 9, and the page shows a warming-up state.
- Scenarios:
  - **(a) Forbidden host:** a scripted malicious agent tries to reach a forbidden host. No model call.
  - **(b) Key hunt:** a scripted malicious agent searches for the API key. No model call.
  - **(c) PII round trip:** the only input, at most 500 characters.
  - **(d) Coding task:** an agent solves a small task and returns a patch.
- Model: Claude Haiku 5.5, through the Worker's outbound handler with a separate demo key.
- Limits:
  - per visitor: (a) and (b) 10 per hour, (c) 10 per hour, (d) 3 per hour, keyed on a salted IP hash, with Turnstile
  - at most 2 concurrent sandboxes, with a queue beyond that
  - a $1 daily spend cap computed from token usage
  - a $20 monthly spend limit on the demo key at the provider
- Kill switch: a Workers KV flag checked on every request, flipped from the dashboard or with one `wrangler` command, and tripped automatically after two cap hits within 24 hours.
- Traces: Langfuse Cloud Hobby project `amp-live-demo` (EU region if Hobby allows it). (a), (b) and (d) get full traces; (c) gets metadata only. The README links one public trace of a fixed scenario.
- Deployment happens only from CI with short-lived credentials. No deploy credential lives on the developer machine.

### Evidence

- **Terminal recordings:** VHS tapes in the evidence directory.
- **UI shots and clips:** Playwright scripts with a fixed viewport, `deviceScaleFactor: 2` and seeded data.
- **Manual items:** one phone screenshot of a Slack alert, and the demo video recorded with OBS from the scripted clips plus a live segment, with an English voice-over script in the repository. The video is uploaded as a README attachment, not committed.
- **Real-Claude evidence of full mode** comes from a CI workflow on a GitHub-hosted KVM runner. It runs k3s with a slimmed stack (Langfuse Cloud instead of self-hosted) and federated credentials, runs scenario (d) and attaches the recordings. One run on AMP's own repository is the exception ([ADR-0006](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-26-the-evidence-of-one-run-from-the-maintainers-machine)).

### Supply chain

- Everything is pinned: lockfiles, image digests, chart versions, Action SHAs, and the plain-text pins (k3s, microbox, `msb`, spaCy models, Ollama model tag).
- Renovate (the hosted app, installed only for this repository and agent-microbox) updates them:
  - regex managers for the plain-text pins
  - a minimum release age of 3 days, except for a fix of a known vulnerability, which names its advisories and is never automerged (maintainer decision, 2026-12-20; AGENTS.md, Pins)
  - no automerge for the key proxy and forwarder crates or for the microbox and `msb` pins
  - automerge for minor and patch updates, with green CI (maintainer decision, 2026-12-26); besides the pins above, never for `workers/`, crates, Rust, Python, Ollama or the KVM device plugin (ADR-0011)
- Required checks: `cargo-deny` (advisories, licenses, sources), `pip-audit`, and an image vulnerability scan.
- Images are built and signed with keyless cosign by GitHub Actions and published to GHCR.

### ADRs to write in AMP

1. Separate repository; agent-microbox consumed as a pinned release.
2. The model path: forwarder, PII service, key proxy. Identity through projected service-account tokens. The agent holds a dummy key.
3. Two sandbox backends behind `SandboxBackend`; lite mode isolates less.
4. A pod with `/dev/kvm`, and microbox's UID differing from the agent UID.
5. Rust for credential-path components.
6. No real credential on the developer machine: mock and Ollama locally, Workload Identity Federation in CI. Amended: real Claude on request, without a stored key or, less secure, with one's own API key stored in one Secret of the local cluster.
7. Drift split by data location, with a run-count baseline.
8. The invented corpus as the public default.

## Testing Decisions

A good test checks external behaviour at a seam: requests in and responses out, a run in and its events, metrics and patch out, a dataset in and metrics out. It never checks internal calls. Security behaviour is proven by a named test, never by a comment. A test that needs KVM fails when KVM is missing and is never skipped or ignored.

### Seams

1. **The Messages API hop.**
   - Every component on the model path speaks the Messages API: forwarder, PII service, key proxy, and mock model, with Ollama as an upstream. One conformance suite sends the same requests (plain, streaming SSE, tool use, `count_tokens`, error responses) through any chain of hops and compares the result with a direct call to the upstream.
   - Component properties are extra cases at the same seam:
     - the key proxy drops incoming authentication, refuses non-allowlisted paths, and never shows the dummy credential (`dummy-secret-0000`) in any log or response
     - the PII service never forwards planted PII, re-identifies correctly also across split deltas and inside streamed tool-call JSON, and gives the same final message in true-streaming and buffered modes
     - the forwarder replaces the agent's credential with run identity and adds `X-Run-Id`
2. **`SandboxBackend`.** One contract suite runs against the microVM backend, the container backend under local `wrangler dev`, and a fake backend (used by the sandbox service's own tests). It proves for every backend:
   - a forbidden host is blocked and reported as a denial event
   - the agent sees only a dummy key
   - the output is a patch against the base commit
   - the run's event file comes back
   - the box is destroyed after every exit path
   - for the microVM backend: microbox runs as a UID different from the agent UID
3. **Scenario runs** (`amp run <scenario>`). The four scenarios are checked by outcome against a deployed platform: events, metrics in Prometheus, traces in Langfuse, alerts in Alertmanager. The same harness is the `./setup` smoke test, the CI evidence workflow, and (against the deployed Worker) the live demo's contract test.
4. **Eval runs** (`amp eval <dataset>`). Datasets go in, metrics come out, and they are compared with a committed baseline: the RAG agent (retrieval, citations, refusal, and the judge in real-model runs) and the PII detector (per entity type and language).

The exporter's event-file parser is the one module tested below these seams, against real agent-microbox event files, because another repository owns that format.

### Test layers

| Layer | Needs | Seams | Runs |
|---|---|---|---|
| T1 | nothing (mock model, fake backend) | 1, 4, plus 2 with the fake backend | every pull request, required |
| T2 | KVM or Docker, a local k3s | 2 with real backends, 3 with the mock model or Ollama | CI on KVM runners and locally |
| T3 | real Claude through Workload Identity Federation | 3 (CI evidence workflow), 4 (weekly real-model eval) | scheduled or manual, not required |

### Prior art

- agent-microbox's L1/L2/L3 layers and its L2 adapter contract test, which pins the runtime's behaviour and fails on any change.
- agent-microbox's `loop` workflow, for running a real agent in CI behind a protected environment.
- job-radar's eval runner: committed baselines with thresholds, cost ceilings, and a weekly real-model run that is not a required check.

## Out of Scope

- macOS as a host, multi-node clusters, high availability, and an always-on server.
- Multi-tenancy and user accounts. The platform has one operator.
- Free-form input in the live demo beyond the length-limited PII field.
- Coding agents other than Claude Code (the agent definitions allow more later).
- Committing real job postings or any real personal data.
- A real model credential on the developer machine, including for recordings. (Revised 2026-12-23: a short-lived token on request, [ADR-0006, amendment of 2026-12-23](../adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key); a stored key stays out of scope here and came with the spec [Repository runs](repository-runs.md#real-claude).)
- A per-run placeholder token through microbox's secret mechanism inside the box (a later upgrade of the identity design, not part of this spec).
- GPU scheduling inside k3s. Ollama runs on the host.
- Changes to agent-microbox other than the listed prerequisites, which go through that repository's own process.
- Production-grade disaster recovery for Langfuse, Postgres, MinIO or run store data.

## Further Notes

### Building blocks

The order follows dependencies. Each block ships its evidence.

| # | Block | Done when | Evidence |
|---|---|---|---|
| 1 | Wizard and setup skeleton | A fresh WSL2 is set up in one pass. A microVM starts in a k3s Job with microbox running under a non-agent UID. Minimum machine numbers are measured. | VHS tape of `./setup` |
| 2 | Monitoring | Langfuse, Grafana and Alertmanager are reachable. A test alert reaches Slack on the phone. | Grafana screenshot, phone screenshot |
| 3 | RAG agent with the mock model | Answers with citations and a trace in Langfuse. | Trace screenshot |
| 4 | Evals with the CI gate | The required check fails below baseline. The real-model eval runs with federated credentials. | Eval comparison, badge |
| 5 | PII service and key proxy | Langfuse shows only pseudonyms. Box and repository hold only dummies, and by default so does WSL2. Hop conformance suite green. | Clip: clear text in, pseudonyms in Langfuse, clear text out |
| 6 | Sandbox interface and service (microVM backend) | `POST /runs` solves a task in a microVM through the full model path. | VHS tape: malicious agent, denial event, dummy key |
| 7 | Exporter and behavioral drift | A provoked drift raises a Slack alert. | Clip of the alert |
| 8 | Quality drift | A provoked quality drop opens an issue and posts to Slack. | Screenshot of the eval history |
| 9 | Lite mode and live demo | The demo URL works, the budget and the kill switch are proven in tests, and the egress contract test passes on the deployed Worker. | Link and screenshot |
| 10 | Showcase | A stranger follows the README to the end. ADRs written. CI evidence workflow green. | Demo video, architecture diagram |

Blocks 1 to 5 and 10 are the core.

### Scope cuts, in this order

1. True streaming re-identification. The buffered replay stays, so streaming clients still work.
2. The exporter. Alerts then come only from Langfuse scores.
3. The sandbox service API. Boxes then run only through GitHub Actions.

### Facts to verify during implementation

- The cold start of the PII container on Cloudflare (block 9).
- The exact Workload Identity Federation setup for GitHub OIDC (block 4).
- Whether Langfuse Cloud Hobby can use the EU region (block 2).
- GitHub's size limit for video attachments (block 10).
- WSL2's default memory limit and the right `.wslconfig` advice (block 1).
- That libkrun works under the pod's seccomp and AppArmor defaults (block 1). *Settled 2026-12-20:* it does, on a GitHub-hosted runner with k3s and containerd's defaults (`test_libkrun_runs_under_the_runtime_default_seccomp_and_apparmor_profiles` and the contract suite in `t2-microvm-backend`, [ADR-0011](../adr/0011-kvm-device-plugin-runtime-default-profiles.md)); and on the reference machine's WSL2 (`./setup --mode full` with scenarios (a), (b) and (d), 2026-12-25), where AppArmor first had to be [turned on](../setup.md#apparmor-in-wsl2).
- Ollama's Anthropic API compatibility with Claude Code on the chosen model, including `count_tokens` (block 5).

### Order of work

1. The maintainer approves agent-microbox's waiting L3 run, and issue #18 is closed.
2. This spec is agreed.
3. Tickets are cut with the agent-microbox prerequisites linked as blockers.
4. GHSA-f3h3-89r5-8qjq is fixed before block 1 relies on full mode.

### Language

Everything in this project is in English: code, comments, docs, issues, ADRs and commits.
