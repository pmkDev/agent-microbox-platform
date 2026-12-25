# CI evidence: real Claude in full mode

The strongest claim AMP makes, a real coding agent working in a microVM through the whole model path with no real credential anywhere but the key proxy, is reproduced by CI, not recorded once (spec: [Evidence](spec/amp.md#evidence), user story 76; [ADR-0006](adr/0006-no-real-credential-on-developer-machine.md), [ADR-0013](adr/0013-ci-evidence-federates-in-its-own-environment.md); ticket #23).

Status: implemented. The mock path ran end to end on CI on 2026-12-20 ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50637318178): setup, both proofs, scenario (d), the watchdog, the leak check, the artefact with the recording; [evidence](evidence/ci-evidence/mock-run.json)). Real Claude Code passed on 2026-12-22 ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50920920606), [evidence](evidence/ci-evidence/claude-run.json)): 3 calls to Haiku 5.5, $0.0045 ([what the first real runs showed](#what-the-first-real-runs-showed)).

| | |
|---|---|
| Workflow | `.github/workflows/ci-evidence.yml` (T3), the pipeline in `.github/ci-evidence/evidence.sh` |
| When | weekly (Thursdays 05:23 UTC) and on dispatch, on `main` only, for Claude; the mock path on every push to `main` or same-repository pull request that changes a file the run depends on ([below](#when-the-mock-path-runs)), and on a mock dispatch or a dispatch on another ref |
| Required check | no |
| Runner | GitHub-hosted `ubuntu-24.04` with KVM, `./setup --mode full --no-monitoring` |
| Scenario | (d), the coding task: `amp run coding-task --agent claude-code` |
| Model | Claude Haiku 5.5, through the forwarder, the PII service and the key proxy |
| Credential | a short-lived Anthropic token from Workload Identity Federation, in the protected `evidence` environment |
| Cost | at most $1 per run, enforced on the runner; the first passing run cost $0.0045 |
| Artefact | `ci-evidence`: the VHS recording, the event file, the patch, the summary |

## A run

1. **The cluster.** `./setup --non-interactive --mode full --no-monitoring --allow-undersized`, as the T2 job [`t2-microvm-backend`](microvm-backend.md) runs it: k3s, the KVM device plugin, the forwarder's certificate, the model path with the mock model, the sandbox service with the microVM backend, and the smoke test (scenarios (a), (b), (d) with the scripted agent, on the mock). The stack is slimmed: no self-hosted Langfuse, Prometheus, Grafana or Alertmanager; traces go to Langfuse Cloud, if configured.
2. **The token** (`evidence-claude` only). `amp-wif-token` (`packages/amp-eval/src/amp_eval/federation.py`, the eval's refresher) exchanges the job's GitHub OIDC token at Anthropic for an access token and keeps it in a mode-0600 file on the runner, refreshed before it expires, each token registered with `::add-mask::` first. It is the only process started with the OIDC request variables; everything after it runs without them, so neither the CLI, the watchdog, kubectl nor the box can mint a token. Its log stays on the runner and is printed only if no token came.
3. **The key proxy's upstream** becomes Anthropic: `helm upgrade amp-key-proxy --reuse-values` with `deploy/values/key-proxy-anthropic.yaml` (upstream `https://api.anthropic.com`, the credential as `Authorization: Bearer`, egress TCP 443 to public addresses only). A loop copies each new token from the file into the Secret `amp/amp-model-credential` (through a pipe into `kubectl replace`, never on a command line) and annotates the key proxy's pod, so the kubelet updates its volume at once; the key proxy re-reads the file on the next call. One `count_tokens` request from the PII service's pod proves that the token reached the key proxy and that Anthropic accepts it; it is free and runs no model. `./setup` never offers this upstream.
4. **The watchdog** (both jobs): `python -m amp_eval.evidence budget` follows the key proxy's log and prices every call ([the cost ceiling](#the-cost-ceiling)).
5. **Scenario (d).** `amp run coding-task --agent claude-code --outputs-dir ...` through a port-forward to the sandbox service. The run's Job pod boots `microbox-claude` (agent-microbox's Claude Code image) under the `amp-forwarder` profile: the agent holds `dummy-secret-0000`, and its only way out is the forwarder on the pod's loopback. Claude Code gets a fixed prompt (`amp_cli.sandbox_scenarios.CLAUDE_CODING_PROMPT`: add `slugify` to `text.py`, change nothing else) and fixed limits: `--model claude-haiku-5-5` (its side calls too, through `ANTHROPIC_DEFAULT_HAIKU_MODEL` and `ANTHROPIC_SMALL_FAST_MODEL`), `--max-turns 12`, its own `--max-budget-usd 0.50`, 8192 output tokens per call, and `--permission-mode acceptEdits`: headless Claude Code otherwise denies every edit and still reports success, as the second real run did on 2026-12-21; commands stay denied, since the prompt needs none. Its JSON result and exit code come back in the patch under `.amp-scenario/`, because microbox keeps no agent output. The check reads the patch's shape (a `def slugify(` of its own in `text.py`, no other file changed, Claude Code exited 0, reported success and was denied no tool, nothing denied by the box, the model reached through the host service); it never runs the agent's code outside the box.
6. **After the run** the Secret holds the dummy again, the refresher stops, and the token file is deleted after the leak check. The token itself expires within minutes (the rule's lifetime is ten minutes at most).
7. **Evidence.** The key proxy's log, scrubbed with the services' redaction rules (`amp_common.redaction` through `python -m amp_eval.scrub`); `python -m amp_eval.evidence summary` writes `summary.json`, `summary.md` (also the job summary) and the recording's pages; the optional Langfuse trace; the tape. A **leak check** (`python -m amp_eval.evidence leak-check`) refuses the upload if any file holds something shaped like an Anthropic key (`sk-ant-...`) or the current token's value, naming the file, never the value. Then `./teardown`.
8. **The recording** is rendered in a job of its own, `recording`, which holds no credential and cannot mint OIDC tokens: it downloads the uploaded evidence, runs VHS's container image (`ghcr.io/charmbracelet/vhs`, pinned by digest) on [`docs/evidence/ci-evidence/coding-task.tape`](evidence/ci-evidence/coding-task.tape), and adds `coding-task.gif` and `coding-task.mp4` to the artefact. A container action sees the job's temporary directory and its OIDC request variables, so third-party code never runs in the job that has them.

### The mock path

`evidence-mock` runs the same pipeline with the scripted agent (`amp run coding-task`) on the mock model, without an environment, a credential or `id-token`, and calls no model. On the way it proves what the real run relies on:

- **The key proxy in the cluster reaches Anthropic.** With the Anthropic values file and the dummy credential, one `count_tokens` request through the key proxy is answered 401 by Anthropic, with an error in Anthropic's shape (`probe-anthropic.json`): TLS with the image's CA certificates, DNS, the NetworkPolicy and the injected header all work. Nothing is billed and no model runs. The key proxy then goes back to the mock (`helm rollback`).
- **The local switch to real Claude works up to Anthropic's answer, and with a stand-in beyond it** ([real Claude on the local cluster](real-claude.md)). First `deploy/upstream.sh claude` with made-up IDs: the token refresher beside the key proxy sends the cluster's identity token, Anthropic refuses the IDs with 400, and the mock model stays. That does not show whether Anthropic accepts such a cluster's identity: it refuses before it looks at it. Then a whole exchange with a stand-in for Anthropic in the cluster (`token-endpoint-stub.yaml`), which checks the identity token's audience, service account and single use: its token, a dummy, reaches it again through the key proxy, `deploy/check-no-real-key.sh` passes meanwhile, and `deploy/upstream.sh mock` removes the pod (`probe-local-switch.json`).
- **The switch with one's own API key works, and the key stays where it belongs** ([real Claude](real-claude.md#with-your-own-api-key)). `type_key.py` types a made-up key at a terminal: Anthropic refuses it with 401, and the mock model stays. Then a stand-in that accepts one dummy key (`api-key-stub.yaml`): scenarios (d) and (b) pass with it, and the dummy key is searched for in every pod's log, the cluster's events and objects, k3s's log, the runs' outputs, every process and the state directory, and found only in its Secret, which `deploy/check-no-real-key.sh` names. Switching back removes it (`probe-own-key.json`).
- **A rotated credential reaches the key proxy.** A second dummy written to the credential file, as the refresher writes tokens, reaches the running key proxy through the Secret: its log says `credential_reloaded` (`probe-rotation.json`).
- The watchdog, the summary, the leak check, the upload and the recording, on the mock run's outputs. Its artefact is `ci-evidence-mock`.

### When the mock path runs

The path filters of `push` and `pull_request` name what the run depends on: the workflow and `.github/ci-evidence/`, `./setup` and `./teardown` with all of `deploy/` (the upstream switch and its values files, the shared functions, the charts), what goes into AMP's images (`crates/`, `packages/`, the Cargo and uv files) and the recording's tape. So most pull requests with code run it, about a quarter of an hour on a hosted runner with no credential and no model call; it is not a required check. `packages/amp-eval/tests/test_ci_evidence_workflow.py` follows the workflow's steps through the scripts, the helmfile and the Dockerfiles, and fails when a file it finds there is not named. The filters cannot start `evidence-claude`, which runs on the schedule and by dispatch only.

## The cost ceiling

`python -m amp_eval.evidence budget` runs on the runner, outside the box and the cluster, and reads what the key proxy, the only holder of the credential, logged for each call: the model and the token counts, cache writes and reads included (`crates/key-proxy`, [log lines](../crates/key-proxy/README.md#log-lines)). It prices each call at Anthropic's prices (`amp_eval.cost.PRICING`: Haiku 5.5 $0.10/$0.50 per million tokens, $0.50/$2.50 above 100K input tokens; a cache write at twice the input price, the one-hour price; a read at a tenth). When the spend plus a reserve of $0.25 for calls still in flight (two calls at Haiku's worst case: 200K input tokens at the long-context price and 8192 output tokens) reaches **$1**, it pulls the kill switch (`amp kill`): the key proxy refuses every call within seconds and the sandbox service ends the run. It also pulls it at once when a call names a model without a price (its cost cannot be bounded) and when its log stream ends early (later calls would go unseen: fail closed). A call whose answer names no model is priced as the dearest model with a price. Its state, `budget.json`, is part of the artefact.

Layers below it, none of which the ceiling relies on: Claude Code's own `--max-budget-usd 0.50` and `--max-turns 12` (in the box, so not trusted), the sandbox service's wall-clock limit (30 minutes, image pull included), and the spend limit the maintainer sets on the evidence workspace at Anthropic.

The first passing run of scenario (d) on Haiku 5.5 took 3 calls and cost $0.0045 at these prices.

## Langfuse Cloud, optional

With `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` in the `evidence` environment (a Langfuse Cloud project, e.g. `amp-evidence`; `LANGFUSE_BASE_URL` optional, Langfuse Cloud EU by default), the run becomes one trace `ci-evidence coding-task`: the task as input, the patch as output, the checks, denials, run id and cost as metadata, and one generation per model call with the model, the token counts and the cost. The key proxy sees no content, so the generations carry none. Without the keys nothing is sent and the run succeeds; a refused upload is a warning, not a failure.

## The maintainer's one-time setup

The eval's federation rules ([evals](evals.md#the-maintainers-one-time-setup)) are bound to the `evals` environment and to `evals.yml` on `main`, so this workflow cannot use them, and should not: a rule of its own can be disabled on its own, and its runs spend in their own workspace ([ADR-0013](adr/0013-ci-evidence-federates-in-its-own-environment.md)).

1. **Anthropic** (Claude Console, [Workload identity](https://platform.claude.com/keys/workload-identity)), the issuer `https://token.actions.githubusercontent.com` from the eval's setup:
   - A workspace for the evidence runs, e.g. `amp-evidence`, with a low spend limit (e.g. $5 a month: a weekly run costs cents, the ceiling is $1).
   - A service account, e.g. `amp-evidence`, organization role developer, member of that workspace only.
   - A federation rule targeting that service account, enabled in that one workspace, `oauth_scope` `workspace:developer`, `token_lifetime_seconds` 600, matching only this workflow on `main` in the `evidence` environment. A job in an environment presents `sub` = `repo:<owner>@<owner id>/<repo>@<repository id>:environment:<name>` (GitHub's subject format with immutable IDs, which this repository's tokens carry; an Anthropic authentication event of 2026-12-21 shows it); `ref` and `workflow_ref` pin `main` and this file:

     ```json
     {
       "subject_prefix": "repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:evidence",
       "audience": "https://api.anthropic.com",
       "claims": {
         "repository_owner": "pmkDev",
         "ref": "refs/heads/main",
         "workflow_ref": "pmkDev/agent-microbox-platform/.github/workflows/ci-evidence.yml@refs/heads/main"
       }
     }
     ```

     A push, a pull request or a dispatch on another ref matches neither this rule nor the eval's (wrong subject, wrong `ref` or `workflow_ref`), whatever GitHub's environment settings say.
2. **GitHub environment `evidence`** (Settings, Environments):
   - Deployment branches and tags: "Selected branches and tags", the branch rule `main` only.
   - Required reviewers: `pmkDev`, leaving administrators unable to bypass. Each run, the weekly one included, then waits for an approval. Leaving the reviewer out lets the schedule run unattended; the rule's `ref` and `workflow_ref` still bind tokens to this workflow on `main` (maintainer decision, ADR-0013).
   - Variables (IDs, not secrets): `ANTHROPIC_EVIDENCE_FEDERATION_RULE_ID` (`fdrl_...`, the rule above), `ANTHROPIC_ORGANIZATION_ID` (the organization UUID), `ANTHROPIC_WORKSPACE_ID` (`wrkspc_...`; required only if the rule covers more than one workspace), `ANTHROPIC_SERVICE_ACCOUNT_ID` (`svac_...`, optional), `LANGFUSE_BASE_URL` (optional).
   - Secrets (optional): `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` of the Langfuse Cloud project for the evidence.
3. Leave `ci-evidence` out of the required status checks.
4. Run `ci-evidence` once by dispatch on `main` (upstream `claude`), approve it in the environment, and check the artefact `ci-evidence`: `summary.md`, `coding-task.gif`, `outputs/events.jsonl`, `outputs/patch.diff`, `budget.json`. Then copy `summary.json` (and, if wanted, the gif) into `docs/evidence/ci-evidence/` in a pull request, as the other blocks' evidence is.

Until step 1 and 2 are done, the weekly run fails with "CI evidence not configured" on purpose, as the weekly eval does: a schedule that cannot run is never green. A dispatch says so and succeeds without calling a model.

A denied exchange answers an opaque 401; the Console's authentication history names the reason.

## What the artefact holds

| File | What |
|---|---|
| `coding-task.gif`, `coding-task.mp4`, `coding-task.tape` | The recording and its source |
| `outputs/events.jsonl` | The run's event file (microbox's, with AMP's run id) |
| `outputs/patch.diff` | The run's patch against the base commit, Claude Code's report included |
| `outputs/run.json`, `outputs/result.json` | The run as the sandbox service reports it, and the scenario's checks |
| `summary.json`, `summary.md`, `view/` | The summary and the recording's pages |
| `budget.json` | The cost watchdog: calls, tokens and spend per model, whether it stopped the run |
| `key-proxy.log` | The key proxy's log, scrubbed |
| `probe-anthropic.json`, `probe-local-switch.json`, `probe-own-key.json`, `probe-rotation.json`, `key-proxy-anthropic-probe.log` | Mock path only: the proofs above |

## What the first real runs showed

The mock path proves the pipeline up to the token exchange and everything after it with a stand-in credential. The rest took three runs with Claude:

1. [2026-12-21](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50910342657): the token exchange was refused. This repository's OIDC subject carries immutable IDs, which the federation rule did not match; the rule above has the right form.
2. [2026-12-21](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50914097477): the model path worked, but Claude Code left `text.py` unchanged, because it had no permission mode that allows edits without a prompt.
3. [2026-12-22](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50920920606): passed ([evidence](evidence/ci-evidence/claude-run.json)).

The passing run shows that:

- the federation rule matches this workflow's token, and Anthropic accepts the token through the key proxy;
- Claude Code in `microbox-claude` works through the forwarder, the PII service and the key proxy, and tries no other host;
- every model call names Haiku 5.5, the side calls included;
- the task fits the limits: 3 calls, $0.0045, and the whole step took 33 seconds, image pull included.

It does not show the limits themselves taking effect: no run has reached `--max-turns`, `--max-budget-usd` or the watchdog's ceiling with Claude.

## Limits

See [limits](limits.md#ci-evidence-limits).
