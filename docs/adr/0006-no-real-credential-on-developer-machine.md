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

## Amendment 2026-12-24: one's own API key on the local cluster

Status: proposed with ticket [#50](https://github.com/pmkDev/agent-microbox-platform/issues/50); accepted when the maintainer merges it. The spec decides that this way exists and where the key may be ([spec: Real Claude](../spec/repository-runs.md#real-claude), user stories 51 and 54).

The setup of the amendment above needs the admin role in an Anthropic organization and about ten minutes. Someone who cloned the repository and wants to see a real agent has an API key at most.

- **One more exception, and only this one:** `deploy/upstream.sh claude-key` stores a real, long-lived credential on the developer machine: one's own Anthropic API key, in one Secret of the local cluster, `amp/amp-own-api-key`. While it is switched on, these sentences above do not hold, and this amendment replaces them:
  - *Decision:* "Real Claude is used only where a short-lived federated credential or a Cloudflare secret exists". One's own long-lived key is the third case. And "The key proxy holds only a dummy credential": it uses the real key.
  - *Consequences:* "The repository, the developer machine and WSL2 hold only dummies". The repository still does; the machine holds the key.
  - *Amendment 2026-12-23:* "No key is stored", and that the machine holds a real credential "for minutes at a time and in memory only". Both hold for `deploy/upstream.sh claude` only. That the check for real keys "holds with both upstreams" is not so with one's own key. And a credential in a Secret was rejected there because it is then in the cluster's datastore on disk; for one's own key that is accepted, because there is nothing in the cluster that could fetch a new one.
- **What does not change:** the mock model is the default, `./setup` never asks for a key, and no key is ever in the repository, a file of the checkout, an argument or an environment variable. CI and the live demo do not use this way.
- **It is the less secure way, and the documentation says so.** A stored key is valid until someone deletes it at Anthropic, while a federated token is valid for minutes. The way without a stored key stays the recommended one.
- **A Secret of its own**, not the one with the dummy: a key proxy that still forwards to the mock model never reads the key, and switching back deletes the Secret instead of overwriting a value.
- **Read once, from the terminal, without echo.** A key as an argument is refused, and one on standard input or in the environment is ignored, because it would already be in the shell's history or a file.
- **The script that reads it is Bash, not Rust.** It holds the key from the prompt until the Secret is written, in a variable that Bash cannot wipe from memory. [ADR-0005](0005-rust-for-credential-path-components.md) asks for Rust and a secret type that wipes itself in the credential path, whose components hold a credential for as long as they run. The script holds the key once, on its way into the Secret. A program in Rust for that would have to be built or downloaded before anyone can switch.
- **A switch that does not finish leaves no key behind**, as far as a script can promise that: an error, Ctrl-C, a closed terminal or an ended pipe goes back to the mock model and deletes the Secret. After a `kill -9` or a power loss nothing runs any more, so the command says beforehand how to look (`status`) and how to clean up (`mock`).
- **The key proxy stays the only component that uses it**, also for the test whether Anthropic accepts it. The alternative, asking Anthropic from the script before switching, would find a wrong key without touching the platform, but it makes the script a second user of the credential ([ADR-0002](0002-model-path-forwarder-pii-service-key-proxy.md)). So a wrong key is tried in the cluster for a moment, and then the mock model comes back.
- **Only API keys** (`sk-ant-api...`). The login of a subscription (`sk-ant-oat...`) is refused, as the spec decides.

What this changes in the consequences above: with one's own key switched on, the cluster's datastore on the machine's disk holds a real, long-lived credential, unencrypted. Whoever is root on the machine or may read Secrets in the namespace `amp` can take it and use it elsewhere until it is deleted at Anthropic. Switching back deletes the Secret, but does not wipe the disk ([limits](../limits.md#real-claude-limits)). The check for real keys fails while the key is stored, on purpose, and names its Secret.

## Amendment 2026-12-26: the evidence of one run from the maintainer's machine

Status: proposed with ticket [#123](https://github.com/pmkDev/agent-microbox-platform/issues/123); accepted when the maintainer merges it. The spec asks for the evidence ([spec: Acceptance](../spec/repository-runs.md#acceptance)) without saying where the run takes place; its [test layers](../spec/repository-runs.md#layers-and-prior-art) put real Claude in the evidence workflow, and this one run is an exception to that too.

With real Claude in a microVM, AMP is to solve a small ticket of its own repository, and the run is kept as evidence (ticket [#64](https://github.com/pmkDev/agent-microbox-platform/issues/64)). That run takes place on the maintainer's machine, with real Claude switched on as the amendment of 2026-12-23 describes.

- **One exception, and only this one:** the evidence of #64's run may come from the maintainer's machine: its patch, check results, run log with process starts, summary, events and factory state. For this run, these sentences above do not hold:
  - *Decision:* "Real-Claude evidence of full mode comes from a CI workflow, never from a recording on the developer machine."
  - *Consequences:* "Real-Claude claims of full mode are reproduced by CI on a GitHub-hosted KVM runner."
- **It is committed only under these conditions:**
  - The run used the way without a stored key, `deploy/upstream.sh claude`.
  - The maintainer has read every file for credentials and personal data first. The leak check of the CI evidence (`python -m amp_eval.evidence leak-check`) runs before that and does not replace it.
  - The evidence says where it was made: on the maintainer's machine, not in CI, with the date, AMP's commit and the model. The README says the same wherever it shows the result.
- **What does not change:** every other real-Claude claim of full mode comes from CI, scenario (d) included. No credential comes nearer to the evidence than before: the box holds a dummy, and the key proxy remains the only component that uses the real one.

The alternative is this run in CI's evidence workflow. It would keep the rule whole and could be repeated by CI. But that workflow is made for scenario (d), with a fixed prompt, a small cost ceiling and a short run; it would need a task, a budget and a time limit of its own. It also would not show what the spec is about, AMP working on a real repository on the developer's machine.

What this changes in the consequences above: for this one result, a reader has to trust the maintainer's record, because CI does not reproduce it.
