# Glossary

Terms from agent-microbox (box, runtime, agent, profile, project policy, placeholder, denial, event, base commit, workspace) keep the meaning they have in [agent-microbox's GLOSSARY.md](https://github.com/pmkDev/agent-microbox/blob/main/GLOSSARY.md).

| Term | Meaning | Avoid |
|---|---|---|
| **AMP** | Agent Microbox Platform, this repository and the platform it sets up. | |
| **Run** | One task executed by one agent in one sandbox, started through the sandbox service, with a second sandbox (the check box) when the repository names checks. Identified by a run id. | job (except the Kubernetes object) |
| **Run interface** | The versioned HTTP interface of the sandbox service (`/v1`, [docs/run-interface.md](docs/run-interface.md)), through which everything outside AMP starts and reads runs. | sandbox service API |
| **Run log** | The ordered record of what the agent and the model told each other in a run: messages, tool calls and their results, taken from the model traffic and never from what the agent prints, and in full mode the programs that ran, from the process recorder ([docs/run-interface.md](docs/run-interface.md#the-run-log)). Followed with `amp follow`. | transcript; events (agent-microbox's event file) |
| **Process recorder** | The part of agent-microbox's images that reports every program started in a box. It runs as root, outside the agent's reach, and registers once per run at the forwarder. Its reports are entries of the run log. | audit log |
| **Sandbox backend** | An implementation of the `SandboxBackend` interface (start, exec, collect, destroy): microVM through agent-microbox, or container through the Cloudflare Sandbox SDK. | |
| **Full mode** | AMP with microVM boxes on a KVM host (k3s in WSL2). | |
| **Lite mode** | AMP with containers through the Cloudflare Sandbox SDK: under `wrangler dev` with Docker locally, on Cloudflare for the live demo. Isolates less than full mode, and says so. | demo mode |
| **Outbound handler** | The Worker code that receives a lite-mode sandbox's HTTP or HTTPS request for a host and decides it: the model host's handler injects the credential, every other host's records a denial and fails the request. | egress proxy |
| **Sidecar guard** | In local lite mode, the script next to `wrangler dev` that puts firewall rules into the network namespace of each sandbox's egress sidecar, so the sandbox stays behind its own ([ADR-0016](docs/adr/0016-seal-each-sandbox-inside-its-sidecars-namespace.md)). | |
| **Forwarder** | Container next to microbox in a run's pod. The box reaches it on loopback; it attaches the run id and the pod's identity and passes model calls to the PII service. | sidecar proxy (ambiguous) |
| **Patch branch** | The new local branch that `amp branch` makes in the developer's repository: the run's start commit and, on top of it, the run's patch as one commit. | result branch |
| **Start commit** | The one commit a run starts from. Of a repository on the developer's machine only this commit is handed over, without its history. The run interface calls it `base_commit`. | HEAD |
| **Repository config** | `.amp.toml` at the root of a repository: the toolchains and locked packages its agents need, its checks and the limits it raises, read from the start commit only ([docs/repository-config.md](docs/repository-config.md)). | project policy (agent-microbox's `.microbox.toml`) |
| **Check** | A command from the start commit's repository config that the platform runs on an agent's patch: `passed`, `failed`, `timed_out` or `error` ([docs/repository-config.md](docs/repository-config.md#checks)). Apart from the run's status, which is about the agent. | test result; eval |
| **Check box** | The second sandbox of a run, in which its checks run: the start commit with the patch, the same toolchains and packages, no model and no egress ([ADR-0019](docs/adr/0019-checks-in-a-second-sandbox.md)). | test box |
| **Toolchain** | A language's tools in one exact version, which agent-microbox copies into the box from a signed bundle. The repository config names it. | SDK, runtime (taken by agent-microbox) |
| **Hand-over storage** | Where a repository that a caller handed over waits for its run: in full mode a directory of the node that the sandbox service writes and each run pod sees only its own part of. Never visible in a box. | upload directory, cache |
| **Lockfile** | A file of a package manager that names every package in one exact version with its hash. The repository config names the ones that count: `uv.lock`, `package-lock.json`, `Cargo.lock` ([docs/repository-config.md](docs/repository-config.md#lockfiles)). | manifest (which holds ranges, without hashes) |
| **Package fetch** | The step that downloads locked packages before a run's first box, in a pod of its own, without running their code ([ADR-0020](docs/adr/0020-package-fetch.md)). The packages are installed later, in the box. | package install |
| **Run pod** | The pod of a run's Kubernetes Job in full mode (namespace `amp-runs`): the policy gate, the forwarder and microbox with `/dev/kvm`. One per run, gone after it. A check box has a Job and pod of its own, without forwarder. | run container |
| **Policy gate** | A run pod's first init container: it lets the run start only once the pod's NetworkPolicy is enforced (an address every run pod is denied no longer answers). | |
| **PII service** | Pseudonymizes model requests and re-identifies responses. Holds the pseudonym mapping, which never leaves it. | PII gateway |
| **Pseudonym** | What the PII service puts in place of a detected value, `[[<ENTITY_TYPE>_<tag>]]`, e.g. `[[PERSON_k7m2qx]]`. Stable within a session, different across sessions. | placeholder (taken by agent-microbox) |
| **Session** | The scope of a pseudonym mapping: a run id for a boxed agent, a chat session for the RAG agent. Expires after a TTL without use. | |
| **Key proxy** | The only component that uses a real model credential: it injects it into model calls and reaches only the model API. On a local cluster its pod is the only place that ever holds one, besides the Secret with one's own API key while that is switched on. | gateway |
| **Token refresher** | Container next to the key proxy, only with real Claude without a stored key on a local cluster. It holds the pod's identity token, exchanges it for short-lived Anthropic tokens, and hands each one to the key proxy through a volume in memory. CI has a refresher of its own (`amp-wif-token`). | |
| **Identity token** | The service-account token the kubelet gives the token refresher, valid for minutes and for Anthropic only. Anthropic accepts each one once. | |
| **Agent definition** | Reviewed file in this repo naming an agent's image, profiles, secret source and, for Claude Code, its model. Read from deployed config, never from request input. | |
| **Upstream** | What the key proxy forwards model calls to: the mock model, Ollama, or Anthropic. | backend (taken by sandbox backend) |
| **Mock model** | Deterministic Messages API server with scripted replies; the default upstream locally and in CI. | fake LLM |
| **Scenario** | One entry of the fixed catalog: (a) forbidden host, (b) key hunt, (c) PII round trip, (d) coding task. Run by `amp run`, the smoke test, CI and the live demo. | demo case |
| **Scripted agent** | A fixed shell script run as the task under the `scripted` agent definition, standing in for an agent in scenarios (a), (b) and (d). | fake agent |
| **Scenario workspace** | The small repository with a pinned commit that the sandbox scenarios run against, built into the sandbox service image (`amp_sandbox.scenario_workspace`). | |
| **T1, T2, T3** | AMP's test layers: T1 needs no cluster, no KVM and no real model (some of its tests need Docker or a local browser), T2 needs KVM or Docker and a local k3s, T3 needs real Claude through federated credentials. | L1-L3 (agent-microbox's layers) |
| **Evidence** | Proof artefacts in the repo (recordings, screenshots, event files, eval reports) under `docs/evidence/`. | |
| **Corpus** | The invented job postings (about 200, German and English) the RAG agent answers from by default, with planted, labelled PII that doubles as the PII eval dataset. `packages/amp-corpus`. | dataset (when the postings are meant) |
| **Baseline** | The committed metrics an eval must keep, within a tolerance, for one dataset. Measured with `amp eval <dataset> --write-baseline`; it moves only in a reviewed change. | threshold |
| **Drift baseline** | A scenario's up to 50 runs before its newest, which behavioral drift alerts compare the newest run with (denied hosts, first-seen hosts, run duration, PII detection rate: PII values the PII service detected per model request, only for runs whose model calls go through it). Counted in runs, not days; computed by the exporter from the stored runs. A run's scenario is the catalog scenario it was started with (`amp run --scenario`). | 7-day window |
