# Evals

Two layers of RAG and PII evals (spec: [Evals and the CI gate](spec/amp.md#evals-and-the-ci-gate), [Drift and alerts](spec/amp.md#drift-and-alerts); [ADR-0006](adr/0006-no-real-credential-on-developer-machine.md), [ADR-0007](adr/0007-drift-split-by-data-location.md)).

| | T1: the gate | T3: the real-model eval |
|---|---|---|
| Workflow | `.github/workflows/ci.yml`, job `python` | `.github/workflows/evals.yml` |
| When | every pull request and every push to `main` | weekly (Mondays 04:41 UTC), on dispatch on `main` and on approved pull requests from this repository that touch prompts, models or retrieval |
| Required check | yes | no |
| Commands | `amp eval pii`, `amp eval rag` | `amp eval rag --real --upstream <key proxy>` |
| Model | the mock model, scripted from the dataset | the RAG agent on Claude Haiku 5.5, judged by Claude Sonnet 5.5 |
| Credential | none (dummies) | a short-lived Anthropic token from Workload Identity Federation |
| Baseline | `packages/amp-eval/src/amp_eval/baselines/{pii,rag}.json` | `packages/amp-eval/src/amp_eval/baselines/rag-real.json` |
| Cost | none | at most $1 per run |

Pull requests that touch prompts, models or retrieval run the real eval too, approval-gated: the `eval` job runs in the protected `evals` environment, so GitHub holds it until a required reviewer approves (maintainer decision, 2026-12-20). A pull request from a fork never gets it: the job runs only when `github.event.pull_request.head.repo.full_name == github.repository`; a fork's run, and a dispatch on a ref other than `main`, only writes a notice (job `no-real-eval`) and calls no model. Main and pull-request runs present the same OIDC subject, `repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:evals`; a pull request federates with its own rule ([setup](#the-maintainers-one-time-setup)).

## The real-model eval in the job

The `eval` job, in the `evals` environment, on `main` and on approved pull requests from this repository, with `contents: read` and `id-token: write` (no other job of the workflow can mint an OIDC token):

1. **Federation check.** The rule is `ANTHROPIC_PR_FEDERATION_RULE_ID` for a pull request and `ANTHROPIC_FEDERATION_RULE_ID` otherwise; a pull request never falls back to main's rule. Without that rule's ID or `ANTHROPIC_ORGANIZATION_ID` in the environment, the weekly scheduled run fails with an error, so a misconfigured weekly eval is never green; a dispatched run or a pull request writes a notice and succeeds without calling any model.
2. **Token refresher** (`amp-wif-token`, `packages/amp-eval/src/amp_eval/federation.py`), in the background. Following Anthropic's documented flow for GitHub Actions ([Use WIF with GitHub Actions](https://platform.claude.com/docs/en/manage-claude/wif-providers/github-actions), [WIF reference: token exchange](https://platform.claude.com/docs/en/manage-claude/wif-reference), [Token lifetime and refresh](https://platform.claude.com/docs/en/manage-claude/workload-identity-federation)), it fetches a fresh GitHub OIDC token with audience `https://api.anthropic.com`, exchanges it at `POST https://api.anthropic.com/v1/oauth/token` (`grant_type` `urn:ietf:params:oauth:grant-type:jwt-bearer`, `assertion`, `federation_rule_id`, `organization_id`, optionally `service_account_id` and `workspace_id`), and writes the `access_token` to the key proxy's credential file (mode 0600, replaced atomically). It refreshes 120 seconds before `expires_in` runs out (at half the lifetime for tokens of four minutes or less), each time with a new GitHub token, because a GitHub token's `jti` is accepted only once and the minted token lives at most twice as long as the GitHub token (about ten minutes). Each new token is registered with the runner through `::add-mask::` before it is written; it is never printed or logged, and the eval process never sees it.
3. **Key proxy**, the release binary, listening on loopback, upstream `https://api.anthropic.com`, credential header `authorization` (`Authorization: Bearer <token>`), re-reading the file when it changes.
4. **`amp eval rag --real`**, with the PII service and the RAG agent in the eval process (their real code, as in the T1 eval), calling the key proxy. It runs without `ACTIONS_ID_TOKEN_REQUEST_*`, so it cannot mint GitHub tokens either.
5. **Artefact** `eval-report` (90 days): `report.json` (per question: retrieval ranks, the answer and citations, refusal, judge scores and reasons, cost), `report.txt`, `summary.md` (numbers only, also in the job summary), `baseline-candidate.json` for a complete run, and the key proxy's log, scrubbed with the services' redaction rules (`amp_common.redaction`, through `python -m amp_eval.scrub`) before upload. The refresher's log is never uploaded; it is printed, masked, only when the token exchange fails.
6. On the **schedule** only (never on a pull request; a drill dispatch has its own issue, below), a verdict of `below_baseline` (the decision is `amp_eval.drift.decide`) opens or updates the one open issue titled "Quality drift: the real-model RAG eval is below its baseline" (job `drift-issue`, the only job with `issues: write`) and posts to Slack (job `drift-slack`, the `alerts` environment's `SLACK_WEBHOOK_URL`; without it the job writes a notice and succeeds).
7. **Drill.** A dispatch on `main` with input `drill: true` proves step 6 without waiting for the schedule: the run is compared with the committed baseline with every metric raised to 2.0, out of reach of any fraction (`python -m amp_eval.drift drill-baseline`), so it ends `below_baseline` and opens or updates a separate issue titled "[drill] Quality drift: ..." and posts a "[drill]" message. A drill that does not end below its raised baseline fails. It calls the model like any run, under the same ceiling.

### The judge

`packages/amp-eval/src/amp_eval/judge.py`. Claude Sonnet 5.5 at effort `low`, with structured output (`output_config.format`, a JSON schema): reasoning, unsupported claims and a 1..5 score for **groundedness** (every statement supported by the postings the agent was given) and for **answer quality** (against the dataset's reference answer, or a refusal for unanswerable questions). The rubric asks for the lower score when in doubt, and the code caps groundedness at 3 when the judge names an unsupported claim. Refusals are not judged (refusal accuracy measures them). A reply that is not the schema, a refusal or a cut-off reply is a judge failure, reported per question and counted; no refusal fallback is enabled, because a fallback model would make some scores incomparable with the baseline.

The judge's calls go through the PII service and the key proxy like the agent's, in the question's session. The eval data is invented, so this is not for privacy: it keeps one model path with the PII service as the key proxy's only client (ADR-0002), and the judge sees the same pseudonyms as the agent's model.

### The cost ceiling

`packages/amp-eval/src/amp_eval/cost.py`. Before every call, the eval adds the call's worst case (input: twice the request's UTF-8 bytes plus 2048 tokens; output: `max_tokens`, 4096) at the model's price to what the run has spent, from the usage of every call before it. If that would pass the ceiling (`--ceiling-usd`, default 1), the call is not made: the run stops, writes its report and exits with code 3. Prices are Anthropic's first-party prices (Haiku 5.5 $0.10/$0.50 per million tokens up to 100K input tokens, $0.50/$2.50 above; Sonnet 5.5 $2/$10). Transient errors (429, 5xx, 529) are retried twice, each attempt reserved again.

### Metrics, baseline, exit codes

`recall_at_k`, `mrr`, `citation_validity` and `refusal_accuracy` as in the T1 eval, now on the model's own answers, plus `groundedness` and `answer_quality` (mean over judged answers, 1..5 as 0..1). The real-model baseline holds them with a tolerance per metric (0.01 for retrieval, which does not depend on the model; 0.05 for the others, two questions in forty), and the SHA-256 of the corpus, the dataset and the judge (model, effort, rubric, schema). A baseline measured on another corpus, dataset, judge or model fails.

The committed baseline was measured by the [weekly run of 2026-12-21](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50799421783) on `main`: recall@5 0.9583, MRR 0.9467, citation validity 0.9839, refusal accuracy 0.975, groundedness 0.9741, answer quality 0.931, for $0.30. It is one run of a model whose answers vary, so the tolerances carry the noise until more runs show its size. It moves only in a reviewed change.

Exit codes: 0 pass (or no baseline measured yet), 1 below the baseline or measured on something else, 2 cannot run, 3 stopped at the cost ceiling.

### Langfuse

With `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` (project `amp-evals`; `LANGFUSE_BASE_URL` optional, Langfuse Cloud EU by default), a complete run becomes a run of the dataset `amp-rag-real`: the questions as items (upserted), per item the outcome (refusal, cited posting ids, gold ranks, errors) and the scores (`groundedness`, `answer_quality`, `refusal_right`). Answer text stays in the artefact. Without the keys nothing is sent.

## The maintainer's one-time setup

1. **Anthropic** (Claude Console, [Workload identity](https://platform.claude.com/keys/workload-identity), "Connect workload", GitHub Actions):
   - Issuer: `https://token.actions.githubusercontent.com`, JWKS discovery.
   - Service account, e.g. `amp-evals`, organization role developer, member of a dedicated workspace for the evals (so its rate and spend limits apply to nothing else).
   - Federation rule for `main`, targeting that service account, enabled in that one workspace, `oauth_scope` `workspace:developer`, `token_lifetime_seconds` 600, matching only this repository's `main` in the `evals` environment. A job in an environment presents `sub` = `repo:<owner>@<owner id>/<repo>@<repository id>:environment:<name>` (GitHub's subject format with immutable IDs, which this repository's tokens carry; an Anthropic authentication event of 2026-12-21 shows it), so `main` is pinned by the `ref` claim:

     ```json
     {
       "subject_prefix": "repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:evals",
       "audience": "https://api.anthropic.com",
       "claims": {
         "repository_owner": "pmkDev",
         "ref": "refs/heads/main",
         "workflow_ref": "pmkDev/agent-microbox-platform/.github/workflows/evals.yml@refs/heads/main"
       }
     }
     ```

   - Federation rule for pull requests, with the same target, workspace, scope and lifetime, and the same subject, so it too requires the `evals` environment. A pull request's run has `ref` `refs/pull/<n>/merge` and its `workflow_ref` ends in that ref, so neither claim is pinned; instead it matches only pull-request runs against `main`:

     ```json
     {
       "subject_prefix": "repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:evals",
       "audience": "https://api.anthropic.com",
       "claims": {
         "repository_owner": "pmkDev",
         "event_name": "pull_request",
         "base_ref": "main"
       }
     }
     ```

     **Recommended: keep both rules.** The alternative is one rule without the `ref` and `workflow_ref` claims, used for both (set both rule variables below to its ID). It is one object less, but then only GitHub's environment settings (deployment branches, required reviewers) stand between any ref in the environment and a token: a change there, such as deployment branches set to "No restriction", would let a branch run mint tokens without review. With two rules, main's rule stays bound to `main` at Anthropic whatever GitHub's settings say, a push from another branch matches neither rule (wrong `ref`, wrong `event_name`), and the pull-request rule can be disabled on its own to stop pull-request runs without touching the weekly eval.
   - Optional defence in depth: a low spend limit on that workspace. Every approved pull-request run costs up to $1 too.
2. **GitHub environment `evals`** (Settings, Environments):
   - Required reviewers: `pmkDev`. Leave "Prevent self-reviews" off while `pmkDev` is the only reviewer (with it on, nobody could approve `pmkDev`'s own pull requests), and leave administrators unable to bypass the protection rules.
   - Deployment branches and tags: "Selected branches and tags", with the branch rules `main` and `refs/pull/*/merge`. GitHub matches these against the run's `GITHUB_REF`; the second is what lets `pull_request` runs into the environment. It also matches a fork's pull request: the job's condition keeps forks out, and the reviewer never approves a fork's run.
   - Variables (IDs, not secrets): `ANTHROPIC_FEDERATION_RULE_ID` (`fdrl_...`, main's rule), `ANTHROPIC_PR_FEDERATION_RULE_ID` (`fdrl_...`, the pull-request rule), `ANTHROPIC_ORGANIZATION_ID` (the organization UUID), `ANTHROPIC_WORKSPACE_ID` (`wrkspc_...`; required only if a rule covers more than one workspace), `ANTHROPIC_SERVICE_ACCOUNT_ID` (`svac_...`, optional), `LANGFUSE_BASE_URL` (optional). Secrets: `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` of the Langfuse Cloud project `amp-evals`.
   - **Before approving** a pull request's run, read its diff: the job runs the pull request's own workflow, token refresher, key proxy and eval code with the federated token, so a change to `.github/workflows/evals.yml`, `packages/amp-eval/src/amp_eval/federation.py` or `crates/key-proxy` needs the closest look. Each new push to the pull request starts a new run that needs a new approval.
3. **GitHub environment `alerts`**: deployment branches restricted to `main`; secret `SLACK_WEBHOOK_URL`, an incoming webhook that can post to the alerts channel only.
4. Leave `evals` out of the required status checks.
5. Run `evals` once by dispatch on `main`, check `report.txt` in the `eval-report` artefact, and commit its `baseline-candidate.json` as `packages/amp-eval/src/amp_eval/baselines/rag-real.json` in a pull request.

A denied exchange answers an opaque 401; the Console's authentication events (Workload identity, Authentication events) name the reason and show every claim of the token, `sub` included. `match_subject_prefix` means the rule's subject is not exactly the token's `sub`: it is compared whole and case-sensitively, and this repository's tokens carry the subject with immutable IDs, `repo:pmkDev@4198905/agent-microbox-platform@1503561815:environment:<name>`.

The CI evidence workflow federates with a third rule of its own, in the `evidence` environment ([docs/ci-evidence.md](ci-evidence.md#the-maintainers-one-time-setup), [ADR-0013](adr/0013-ci-evidence-federates-in-its-own-environment.md)); neither eval rule matches it.

## Fallback

If federation is blocked (ADR-0006): a long-lived eval key with a low spend limit, as the secret `ANTHROPIC_EVAL_API_KEY` of the `evals` environment, written to the key proxy's credential file in place of the refresher, with credential header `x-api-key`. It is not wired: switching to it is a reviewed change of `evals.yml`, and the README then states the exception.

## Locally

No eval uses a real credential on the developer machine: the real-model eval runs in CI only (ADR-0006). `amp eval rag --real --upstream <url>` runs against any Messages API, e.g. the mock model; the T1 tests (`packages/amp-eval/tests/test_real_rag_eval.py`) run it that way, with a fake clock and pricing table.

## Open points

- **The worst-case bound** assumes a token is at least one byte of request text; the real tokenizer is not available offline. The bound is far above real usage, so the run can stop early only if the dataset grows a lot.
- **Judge effort** is `low` to keep a run well under $1 (the first real run cost $0.30, $0.27 of it the judge's). There is room to raise it, which would move the baseline.
- **Masking**: the refresher registers every token with `::add-mask::` while the eval step runs. A token refreshed after the step ended would not be masked, but nothing prints it.
