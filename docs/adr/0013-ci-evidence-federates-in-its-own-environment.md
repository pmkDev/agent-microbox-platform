# ADR-0013: The CI evidence run federates in its own environment, with its own rule

- Status: accepted (maintainer decision, 2026-12-20, with a required reviewer on `evidence` and the mock path's unauthenticated `count_tokens` probe kept)
- Date: 2026-12-20
- Spec: [Evidence](../spec/amp.md#evidence) ("Real-Claude evidence of full mode comes from a CI workflow ... federated credentials"), user story 76; [ADR-0006](0006-no-real-credential-on-developer-machine.md); ticket #23

## Context

ADR-0006 lets CI use real Claude only with a short-lived federated credential, through a federation rule bound to this repository's `main` and the protected `evals` environment, plus a second rule for approval-gated pull requests. The CI evidence workflow (`.github/workflows/ci-evidence.yml`) needs real Claude too, for scenario (d) in full mode. The eval's rules cannot serve it as they are: main's rule pins `workflow_ref` to `evals.yml@refs/heads/main`, and both match only the subject `...:environment:evals`.

Options:

1. **Its own protected environment `evidence` (branch `main` only, required reviewer `pmkDev`) and a third federation rule**, with the same claims as main's eval rule but the subject `repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:evidence` and `workflow_ref` pinned to `ci-evidence.yml@refs/heads/main`, targeting a service account in a workspace of its own. Implemented.
2. Run the evidence job in the `evals` environment and widen main's eval rule (drop `workflow_ref`, or add a second rule for the same subject). Fewer objects, but every workflow that may use `evals` then federates with the evals service account in the evals workspace, the two runs share one spend limit, and stopping one stops both.
3. A long-lived, low-limit key as an environment secret (ADR-0006's fallback). Rejected while federation works.

## Decision

- Option 1. The job `evidence-claude` is the only job of the workflow with `id-token: write`, runs only on `main` (schedule or dispatch), in the environment `evidence`. Its rule's ID is the environment variable `ANTHROPIC_EVIDENCE_FEDERATION_RULE_ID`, a name of its own, so a repository-level variable for the eval can never be picked up by mistake. The exact rule and settings are in [docs/ci-evidence.md](../ci-evidence.md#the-maintainers-one-time-setup).
- The token is minted by `amp-wif-token`, the eval's refresher, the only process given the OIDC request variables; the key proxy in the cluster holds it through its Secret while the run lasts, and the dummy afterwards.
- Every other run of the workflow (pushes and pull requests that touch the pipeline, mock dispatches, dispatches on other refs) uses the mock model in a job without an environment, a credential or `id-token`. Forks never run it.
- The VHS container (third-party code) runs in a job without credentials, never in the job that can mint tokens.
- Per run, a watchdog on the runner pulls the kill switch before $1 of model spend, from the key proxy's log.

## Consequences

- The maintainer sets up a third rule, a service account, a workspace with its own spend limit and an environment (docs/ci-evidence.md). Disabling the evidence rule stops the evidence runs and nothing else.
- With a required reviewer, every run, the weekly one included, waits for an approval; without one, the schedule runs unattended, still bound to this workflow on `main` by the rule. Which one is the maintainer's decision; the documented default is the reviewer.
- Like the eval, the job runs code from `main` with a federated token: a change to `ci-evidence.yml`, `.github/ci-evidence/`, `deploy/values/key-proxy-anthropic.yaml` (where the token is sent; in `.github/ci-evidence/` until ticket #49), `amp_eval/federation.py`, `amp_eval/evidence.py` or `crates/key-proxy` needs the closest review. The rule's `workflow_ref` pins the file, not the code it runs.
- `subject_prefix` matches the whole `sub` exactly and case-sensitively, unless it ends in `*`; the rule's has none, so no other environment matches it. Its subject carries the owner's and the repository's immutable IDs (`repo:pmkDev@4198905/agent-microbox-platform@1503561815:...`), which is what GitHub issues for this repository: a rule with the plain `repo:pmkDev/agent-microbox-platform:...` subject failed with `match_subject_prefix` on 2026-12-21.
