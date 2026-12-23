# ADR-0006: No real credential on the developer machine

- Status: accepted (maintainer decision)
- Date: 2026-12-19
- Spec: [Evals and the CI gate](../spec/amp.md#evals-and-the-ci-gate), [Components](../spec/amp.md#components), [Live demo](../spec/amp.md#live-demo-lite-mode-on-cloudflare), [Evidence](../spec/amp.md#evidence)

## Context

A stranger must be able to set up AMP without a model provider account, and a key on a developer machine or in WSL2 can leak through shell history, logs, recordings or a compromised tool. Real Claude is still needed for the real-model eval, the live demo and real-Claude evidence.

Rejected for CI: a long-lived eval key stored as a repository secret. It stays only as a documented fallback (below).

## Decision

- Locally, the key proxy's upstream is the mock model (default) or Ollama on the host GPU (optional). The key proxy holds only a dummy credential.
- Real Claude is used only where a short-lived federated credential or a Cloudflare secret exists:
  - CI: Anthropic Workload Identity Federation from GitHub's OIDC token, with a federation rule bound to this repository's `main` and the protected `evals` environment, and a second rule for approval-gated pull requests (amendment below). The maintainer does the one-time setup.
  - Live demo: a separate demo key as a Cloudflare secret, with a $20 monthly spend limit at the provider.
- Deployment to Cloudflare happens only from CI with short-lived credentials.
- Real-Claude evidence of full mode comes from a CI workflow, never from a recording on the developer machine.
- Fallback if federation is blocked: a long-lived, low-limit eval key in the protected `evals` environment. The README would state this exception.

## Consequences

- Local runs use weaker models than CI and the live demo; the README says so.
- The repository, the developer machine and WSL2 hold only dummies (`dummy-secret-0000`); a test and a grep check this.
- Real-Claude claims of full mode are reproduced by CI on a GitHub-hosted KVM runner.

## Amendment 2026-12-20: approval-gated pull-request runs

Maintainer decision. The spec asks for real-model eval runs on pull requests that touch prompts, models or retrieval, which a rule bound to `main` cannot serve. Such pull requests from this repository now run the real eval in the protected `evals` environment, whose required reviewer (the maintainer) approves each run; fork pull requests never do. Both kinds of run present the subject `repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:evals`. Main's rule stays bound to `main`; pull requests federate with a second rule with the same subject and no `ref` claim, limited to `pull_request` runs against `main` ([docs/evals.md](../evals.md#the-maintainers-one-time-setup)). A pull request's run executes that pull request's code with a federated token, so the reviewer's approval, after reading the diff, is the control; the token stays short-lived and confined to the evals workspace.

## Amendment 2026-12-23: real Claude on the local cluster, without a stored key

Maintainer decision ([spec: Real Claude](../spec/repository-runs.md#real-claude), ticket [#49](https://github.com/pmkDev/agent-microbox-platform/issues/49)). AMP is to work on real repositories on the developer's machine, for which the mock model and a local model are not enough.

- **The default does not change.** `./setup` deploys the mock model or Ollama and only dummies, and never switches to real Claude.
- **Real Claude is an explicit command**, `deploy/upstream.sh claude`, and `deploy/upstream.sh mock` ends it. `amp run` names the active upstream before a run.
- **No key is stored.** The cluster's own identity, a projected service-account token of the key proxy's pod, is exchanged for short-lived tokens through Anthropic's Workload Identity Federation. The cluster is not reachable from the internet, so its public keys are uploaded to an issuer of their own; the rule matches exactly this service account and targets a workspace of its own with a $20 monthly limit.
- **The token exists only in the memory of the key proxy's pod.** A sidecar, the token refresher (`crates/token-refresher`), writes it into a memory volume that the pod's two containers share. The alternative, CI's way of writing each token into the key proxy's Secret, was rejected here: it needs a process on the developer machine that sees every token and may write Secrets, and it leaves the token in the cluster's datastore on disk.
- **The sidecar follows [ADR-0005](0005-rust-for-credential-path-components.md)**: Rust, a secret type that wipes on drop, a distroless image without a shell, non-root, a read-only root filesystem. Reusing CI's Python refresher was considered and rejected (maintainer decision, 2026-12-23); CI keeps it. It is a container of its own, not a part of the key proxy, so that the key proxy never has the pod's identity and gains no code that talks to a token endpoint. Both containers share the pod's NetworkPolicy, which needs nothing more: they reach the same host.
- **What holds what** ([ADR-0002](0002-model-path-forwarder-pii-service-key-proxy.md)): the token refresher holds the identity token and each new Anthropic token until it has written it; the key proxy holds the Anthropic token and remains the only component that uses it.

What this changes in the consequences above: with real Claude switched on, the developer machine holds a real credential, for minutes at a time and in memory only. Whoever is root on the machine or administrator of the cluster can read it there or have the cluster issue the same identity; the workspace's limit bounds the damage, and disabling the rule at Anthropic ends it. The check for real keys (`deploy/check-no-real-key.sh`) holds with both upstreams.
