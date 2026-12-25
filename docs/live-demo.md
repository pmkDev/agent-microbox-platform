# Live demo (lite mode on Cloudflare)

Status: built and tested locally; deployed only by CI from `main` ([`.github/workflows/live-demo.yml`](../.github/workflows/live-demo.yml)), after the maintainer's setup below. Spec: [Live demo](spec/amp.md#live-demo-lite-mode-on-cloudflare), user stories 37 to 39 and 64 to 72, building block 9; ticket [#22](https://github.com/pmkDev/agent-microbox-platform/issues/22). Credentials: [ADR-0010](adr/0010-live-demo-deploy-credential.md) (accepted).

**The demo runs containers, not microVMs.** Containers share the host kernel and isolate less than full mode's microVMs; the page says so first. It is lite mode's [container backend](container-backend.md) on Cloudflare Containers, with the limits in [limits](limits.md#live-demo-limits).

## What a visitor sees

One page with the scenario catalog, a Turnstile check and one button per scenario:

| Scenario | What runs | Model |
|---|---|---|
| (a) forbidden host | The scripted agent of `amp run forbidden-host` in a sandbox; the page shows every attempt's curl exit code and the handlers' denial events. | none |
| (b) key hunt | The scripted agent of `amp run key-hunt`; the page shows what it found: the dummy key only. A found key other than the dummy is never shown, only its first characters, and fails the run. | none |
| (c) PII round trip | The visitor's text (at most 500 characters) through the PII service: what the model saw (pseudonyms), the entity counts and the re-identified answer. | Claude Haiku 5.5 |
| (d) coding task | A scripted agent asks the model for the scenario workspace's missing `slugify`, appends it, runs the workspace's test and hands back the patch. | Claude Haiku 5.5 |

(a), (b) and (d) use the same scripts and the same workspace as `amp run` (`src/demo/tasks.json`, `src/demo/scenario-workspace.ts`; T1 tests in `packages/amp-cli` and `packages/amp-sandbox` keep them identical). (d) differs from `amp run coding-task` only in asking the real model instead of the mock's echo.

## How it is built

The demo Worker (`workers/sandbox/src/demo/`, config `workers/sandbox/wrangler.demo.jsonc`) is the container backend's Worker with the demo around it: `RunSandbox`, `Registry`, `DeniedOutbound` and the sandbox API come unchanged from `src/index.ts`.

| Piece | Where | What it does |
|---|---|---|
| Page and API | `app.ts`, `page.ts` | `GET /` (the page, with a per-response CSP nonce), `GET /api/status`, `POST /api/runs`, `GET /api/runs/<id>`. Every request reads the kill switch first. |
| `DemoGate` | `gate.ts` | One Durable Object: per-visitor limits, the queue for the two sandboxes, the day's spend, cap hits and the auto-trip, the alerts due. |
| `DemoRun` | `runs.ts` | One Durable Object per sandbox run: waits for its turn from its alarm, then starts, executes, collects and destroys the run's `RunSandbox`, exactly as the sandbox service does through `ContainerBackend`. |
| `PiiContainer` | `index.ts`, `pii.ts` | The PII service's own image (`packages/amp-pii-service/Dockerfile`) on Cloudflare Containers, instance type `standard-1`, `enableInternet: false`. Started on the first (c), asleep after five idle minutes; the page says it may be warming up. |
| Model handlers | `metered.ts` | The demo's `ModelOutbound` replaces `src/index.ts`'s for sandboxes (a Durable Object's `ctx.exports` are the main module's exports, so `RunSandbox` installs the demo's handler here and the plain one under `wrangler dev`); `PiiModelOutbound` serves the PII container. Both are the key proxy's role plus the budget. |
| Alerts | `alerts.ts` | The Worker's cron trigger, every 15 minutes, posts spend and kill-switch alerts to Slack. |
| Traces | `trace.ts` | Langfuse Cloud, project `amp-live-demo`, through its batch ingestion API with plain fetch. |

Scenario (c) in detail: the Worker calls the PII service in one PII session (the run id) twice: `POST /amp/v1/pseudonymize` gives the text as the model will see it and the entity counts; `POST /v1/messages` sends it as a Messages API call, which the PII service pseudonymizes, sends to `https://api.anthropic.com` (intercepted by `PiiModelOutbound`, which injects the demo key) and re-identifies. The PII service runs with `--worker-token-env` (it accepts only a token the Worker made when it started the container, passed in the container's environment), `--upstream-ca-file` (it trusts only Cloudflare Containers' CA, which re-signs the intercepted HTTPS), `--store memory` and `--ttl-seconds 120`. Every other host the PII container asks for is blocked and logged by host name only.

## Limits, budget and kill switch

- **Turnstile:** every run needs a fresh token from the widget `amp-live-demo` (Managed mode), checked with siteverify before anything is counted. No secret or no answer from siteverify: no run.
- **Per visitor and sliding hour:** 10 runs of (a), 10 of (b), 10 of (c), 3 of (d) (`RUNS_PER_HOUR`). The key is SHA-256 of a random salt and the address (`cf-connecting-ip`); the salt is made inside `DemoGate`, rotated every UTC day and never leaves it. The address is never stored; a visitor's hash is deleted an hour after their last run.
- **At most two sandboxes at once.** Later visitors queue in order (at most 20 waiting) and see their position. A queued run whose page stops asking for it for a minute leaves the queue; a slot whose run never reports back is freed after five minutes.
- **Daily cap: $1**, computed from token usage. Each answer's usage is priced at Claude Haiku 5.5's list prices ($0.10 and $0.50 per million input and output tokens up to 100K prompt tokens, $0.50 and $2.50 beyond; cache writes at twice and cache reads at once the input price, which is above Anthropic's cache prices, so the cap errs early) and added to the day's spend. Below the cap a call may start; once it is reached, model calls get `429` with "the live demo's daily model budget is used up; it resets at 00:00 UTC" and the page says (c) and (d) resume at midnight UTC, while (a) and (b) still run. A call already running when the cap is reached completes, so the day can end slightly above $1 (at most the calls in flight: each is capped at `max_tokens` 1024).
- **What a model call may be:** only `claude-haiku-5-5`, `max_tokens` at most 1024, no server tools (web search, code execution), no MCP servers, no containers: everything else is billed outside token usage and refused with `403`.
- **Kill switch:** the Workers KV key `kill-switch` in the namespace `amp-live-demo-demo-flags` (binding `DEMO_FLAGS`). Absent, `off`, `false` or `0`: running; anything else: stopped. When it cannot be read the demo counts as stopped. The page, the API, the queue and both model handlers check it. KV caches a read at the edge for up to a minute, so a flip takes up to a minute everywhere.
- **Auto-trip:** the day the cap is reached is a cap hit; when a cap hit is the second within 24 hours, the Worker sets the kill switch to `on: auto-trip: the daily cap was hit twice within 24 hours (<time>)`. It stays on, across the midnight reset, until the operator turns it off.
- **Provider limit:** the demo key belongs to the Anthropic workspace `amp-live-demo` with a $20 monthly spend limit, so a bug in the limits above still cannot cost more.

## Traces and alerts

- **Langfuse Cloud**, project `amp-live-demo`, host `https://cloud.langfuse.com` (EU; `LANGFUSE_HOST` in `wrangler.demo.jsonc`). (a), (b) and (d) get full traces: the task, the whole result, and for (d) each model call with its input, output, usage and cost, under the sandbox id as trace id. (c) gets one trace with metadata only: `input_length`, `entity_counts`, `latency_ms`, `cost_usd`, `input_tokens`, `output_tokens`; it is built by a function whose argument has no field for text. Without the Langfuse keys tracing is off and the page says so.
- **Slack**, through an incoming webhook: half of the day's cap spent, the cap reached, the kill switch turned on (with its reason) and off again, each once. Without the webhook the alerts are a log line and the page says alerts are not configured. An alert whose post fails is not retried.

## Scenario (c) stores no visitor text

The text exists only in the request that carries it and in the PII container's memory: its pseudonym mapping, in memory only, which expires two idle minutes after the run and is dropped by the next request, or with the container's memory when it sleeps after five idle minutes. It is never written to Workers KV, Durable Object storage, logs, traces, alerts or errors: an error is a fixed code mapped to a fixed message. The Worker logs only its own structured lines (`observability.logs.invocation_logs` is off, query strings are redacted), and the PII service logs only metadata. The text, pseudonymized, does reach Anthropic as the model input, under the demo workspace's data retention.

Proven by two canary tests: `workers/sandbox/test/demo-canary.test.ts` plants a canary (and an e-mail address and a name) in the text, sends it through the app, gate, PII round trip, metered model handler, tracer and alerts as `index.ts` wires them, on the success path and when the PII service is down, the model errors with a message quoting the request, the budget runs out and the kill switch trips mid-call; it then searches the console, KV, both Durable Object stores, Langfuse, Slack, Turnstile and every error body, with positive controls that the canary did reach the visitor and the model. `packages/amp-pii-service/tests/test_live_demo.py` does the same for the PII service's own log in the demo configuration.

## Deployment

Only `.github/workflows/live-demo.yml` deploys, on pushes to `main` that touch the demo (or by hand with `workflow_dispatch`, from `main`), in the GitHub environment `live-demo`. The job checks and tests the Worker (`npm run check`, `npm test`), then `deploy/live-demo.sh deploy`:

1. makes a fresh sandbox API token, writes the Worker secrets to a mode-0600 file and runs `wrangler deploy --config wrangler.demo.jsonc --secrets-file` (it builds the sandbox image and the PII service image and pushes them to Cloudflare's registry; the first deploy also creates the KV namespace);
2. waits for `/healthz`, then runs the **egress contract test against the deployed Worker**: `packages/amp-sandbox/tests/deployed_live_demo.py` with `AMP_LIVE_DEMO_URL` and `AMP_LIVE_DEMO_API_TOKEN`. It drives the sandbox API with `ContainerBackend` and proves: a forbidden host is blocked over HTTP and HTTPS and is a denial event; the model host answers a free `count_tokens` with the Worker's key while the agent holds only the dummy and no `sk-ant-` key appears anywhere; the demo's handler refuses other models; plain HTTP to the model host is a denial; other ports and public DNS reach nothing; over IPv6, for which Cloudflare gives a sandbox internal addresses only, neither HTTP, HTTPS nor DNS reaches a public address; the exporter reads the event file; the page states that containers isolate less, no run starts without Turnstile, and the sandbox API refuses without its token. Without the two variables it fails, never skips;
3. replaces the sandbox API token by a value nobody keeps, whatever happened before.

The same workflow with `action: kill-switch-on` or `kill-switch-off` flips the kill switch (`deploy/live-demo.sh kill-switch on|off`).

### Which workflow run waits for which

Every `live-demo` workflow run waits for an approval, and may hold its concurrency group while it does. So only deploys share one:

- **A kill switch workflow run waits for no other** and is in no group: no deploy can hold it up or cancel it, waiting or running. It asks for its own approval at once. A flip and a deploy at the same time do not undo each other: the flip writes only the Workers KV key, which the deploy never writes, and the deploy uploads only the Worker, its containers and its secrets.
- **Kill switch workflow runs do not wait for each other either,** or an `off` that nobody approved would hold up an `on`. The one that runs last wins: cancel a waiting one you no longer want, and approve the second flip only when the first has finished.
- **A newer deploy replaces an older one that has not started.** Before it asks for its approval, the job `supersede` cancels older deploys that wait for an approval, for the group or for a runner ([`.github/live-demo/deploy_queue.py`](../.github/live-demo/deploy_queue.py)). It is the only job that may cancel runs (`actions: write`); it has no environment, so no secrets. If the newer deploy is then rejected or fails, nothing is deployed and the older one stays cancelled: re-run the newest one.
- **A deploy that has started is never cancelled half-way, and two never run at the same time.** The newer one waits for it (group `live-demo`), before or after its own approval. If an older deploy is approved just as a newer one cancels it, the older one stops by itself: its first step fails when a newer deploy is unfinished.
- **To deploy an older commit again,** first cancel or finish every newer deploy, then re-run all jobs of its workflow run. A re-run of only the failed jobs skips `supersede`: it waits behind newer deploys and cannot cancel one. If an old deploy asks for approval after a newer one, cancel it unless you want the older commit live. Do not re-run workflow runs from before this change (#90): they presumably use the old workflow file, without these rules.

## The maintainer's setup

Done already: the Cloudflare account on Workers Paid; the Turnstile widget `amp-live-demo` (Managed mode; its site key `0x4AAAAAAG4tEnD29y75lLI4` is public and in `wrangler.demo.jsonc`); the Anthropic workspace `amp-live-demo` with a $20 monthly spend limit and its key.

1. **GitHub environment `live-demo`** (Settings → Environments): required reviewer: the maintainer; deployment branches: `main` only.
2. **Cloudflare API token** (Cloudflare dashboard → Manage account → Account API tokens → Create token, custom): permissions on this account only: Workers Scripts Edit, Workers KV Storage Edit, Containers Edit, Account Settings Read; TTL: an end date at most 90 days ahead. Put a renewal reminder in the calendar ([ADR-0010](adr/0010-live-demo-deploy-credential.md)).
3. **Secrets and variables of the environment `live-demo`:**

| Name | Kind | Holds | Where the maintainer gets it | Without it |
|---|---|---|---|---|
| `CLOUDFLARE_API_TOKEN` | secret | the scoped, expiring account API token (step 2) | Cloudflare dashboard | no deploy |
| `CLOUDFLARE_ACCOUNT_ID` | variable | the account id (not secret) | Cloudflare dashboard, account home, "Account ID" | no deploy |
| `ANTHROPIC_DEMO_KEY` | secret | the demo key of the Anthropic workspace `amp-live-demo`; becomes the Worker secret `MODEL_CREDENTIAL` | Claude Console, workspace `amp-live-demo`, API keys | no deploy |
| `TURNSTILE_SECRET_KEY` | secret | the widget `amp-live-demo`'s secret key; becomes the Worker secret of the same name | Cloudflare dashboard → Turnstile → `amp-live-demo` → Settings | no deploy |
| `LANGFUSE_PUBLIC_KEY` | secret | the public key of the Langfuse Cloud project `amp-live-demo` | Langfuse Cloud (EU) → project `amp-live-demo` → Settings → API keys | deploys without tracing, with a notice |
| `LANGFUSE_SECRET_KEY` | secret | its secret key | the same | deploys without tracing, with a notice |
| `SLACK_WEBHOOK_URL` | secret | an incoming webhook that posts to the alerts channel (the same URL as in the `alerts` environment; a job can read one environment only) | Slack app → Incoming Webhooks | alerts are only logged, with a notice |

4. **First deploy:** merge to `main` (or run the workflow on `main` by hand) and approve the `live-demo` environment. The job summary and the environment show the URL, `https://amp-live-demo.<account subdomain>.workers.dev`.
5. **Turnstile hostname:** in the widget `amp-live-demo`'s settings, replace the placeholder hostname by the Worker's `amp-live-demo.<account subdomain>.workers.dev`. Until then the widget does not render there and no run can start; the egress contract test does not need it.
6. **Langfuse:** create the project `amp-live-demo` on Langfuse Cloud (EU region if the Hobby plan allows it; if not, set `LANGFUSE_HOST` in `wrangler.demo.jsonc` to the region's host), then add the two keys and deploy again. Make one trace of a fixed scenario public and link it from the README.

### Flipping the kill switch

Fastest: the Cloudflare dashboard → Storage & databases → Workers KV → `amp-live-demo-demo-flags` → key `kill-switch`: value `on` (or any text, which the page and alerts show as the reason) stops the demo; `off` or deleting the key resumes it. Or run the `live-demo` workflow with `kill-switch-on` or `kill-switch-off` (it needs the environment's approval, but [waits for no deploy](#which-workflow-run-waits-for-which)). With wrangler and a Cloudflare token, from a machine that may hold one (none by ADR-0006, so normally not): `npx wrangler kv key put --config wrangler.demo.jsonc --binding DEMO_FLAGS --remote kill-switch on`. After an auto-trip, find out why before turning it off: the alert and the Worker's `amp-demo.cap.hit` log lines say when the cap was hit.

## Tests

| Test | Layer | Proves |
|---|---|---|
| `workers/sandbox/test/demo-gate.test.ts` | T1 (node) | the per-visitor limits (10/10/10/3 per sliding hour, per visitor, salted hash, no address stored, swept); two sandboxes at once with an ordered queue, lease and idle expiry; the $1 cap and its reset at 00:00 UTC; the auto-trip on the second cap hit within 24 hours, not after 25 hours, and that it stays on; the alerts, each once |
| `workers/sandbox/test/demo-model.test.ts` | T1 | pricing from usage, also streamed; the kill switch flag (fail closed); the metered handler: credential injection, the model and billing policy, refusal while stopped, the cap stopping calls, the auto-trip through real calls, counting a stream the sandbox stops reading |
| `workers/sandbox/test/demo-app.test.ts` | T1 | the page's isolation statement, site key and CSP; the kill switch on every request and for queued runs; Turnstile for every run; the limits and the budget through the API; the queue; full traces of sandbox runs; a leaked key is never shown |
| `workers/sandbox/test/demo-canary.test.ts` | T1 | scenario (c) stores no visitor text in any sink, on success and on four failure paths |
| `workers/sandbox/test/demo-parts.test.ts` | T1 | Turnstile verification fails closed; tracing off without keys, never failing a run; alerts to Slack and without a webhook; a failed run frees its slot |
| `packages/amp-pii-service/tests/test_live_demo.py` | T1 | the PII service's demo configuration: the Worker's token from the environment only, at least 32 characters, not combined with service accounts; an HTTPS upstream trusted through the given CA only; no visitor text in its log |
| `packages/amp-sandbox/tests/test_scenario_workspace.py`, `packages/amp-cli/tests/test_live_demo_tasks.py` | T1 | the demo's workspace bundle and scripts are `amp run`'s |
| `packages/amp-sandbox/tests/deployed_live_demo.py` | after each deploy, in CI | the egress contract against the deployed Worker (above); its requests carry a `User-Agent` of their own, because Cloudflare refuses Python's default one on `workers.dev` (error 1010) |
| `packages/amp-sandbox/tests/test_deployed_live_demo_client.py` | T1 | that the contract test's requests get past that check, against a stub |
| `packages/amp-charts/tests/test_live_demo_workflow.py` | T1 | [which workflow run waits for which](#which-workflow-run-waits-for-which): the workflow file is evaluated and the script run against a stand-in for `gh`; not GitHub's own queue |

Before it was committed, the demo Worker also ran under local `wrangler dev` (without the PII container, whose image build needs network access the session did not have) with a stub upstream: `deployed_live_demo.py` passed against it (7 of 7, also with the kill switch on), scenarios (a) and (b) passed through the public API and `DemoRun`, (d)'s script produced a patch through the demo's metered handler, and a call naming another model got the demo handler's `403`, which shows that `RunSandbox` installs the demo's `ModelOutbound`.

## Not verified yet

These need the deployed demo and are checked by the first deploy or by the maintainer:

- The PII container's cold start on Cloudflare (spec: "Facts to verify", block 9) and that its image fits `standard-1`'s 8 GB disk; the page waits up to three minutes.
- That Cloudflare mounts its CA at `/etc/cloudflare/certs/cloudflare-containers-ca.crt` in the PII container as in the sandboxes (without it the PII service does not start, and (c) answers "not available").
- The permission group names for the API token (step 2), which this session could not read from Cloudflare's docs.
- Langfuse's batch ingestion API accepting `usageDetails` and `costDetails` as sent, and whether the Hobby plan has the EU region.
- That `wrangler kv key put --binding DEMO_FLAGS --remote` finds the namespace that the deploy created without an id in the config (wrangler 4.173.1's code reads it from the deployed Worker's settings).
- That GitHub queues, cancels and asks for approvals as [described above](#which-workflow-run-waits-for-which): only runs on `main` can show it. GitHub's docs do not say whether a job takes its concurrency group before or after the approval; the workflow is written to be right either way.
