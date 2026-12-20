# Evidence

<!-- Written by `uv run --locked amp evidence index` from amp_cli/evidence.py; a T1 test fails when it is stale. -->

Every building block of the [spec](../spec/amp.md#building-blocks) with the files that prove it, what makes each, and what that needs. Scripts re-render the evidence; what only a credential or a person can produce says so, and nothing stands in for it.

```sh
uv run --locked amp evidence list                   # blocks, files, what each needs
uv run --locked amp evidence render evals live-demo # re-render what this machine can
uv run --locked amp evidence render 6 --dry-run     # what a render would run
```

| Renders in | What |
|---|---|
| [`evidence`](../../.github/workflows/evidence.yml) | evals, the scenario recordings of blocks 6 and 9, the live demo's page (seeded); on every change to them |
| [`t2-setup`](../../.github/workflows/t2-setup.yml) | the setup recording and the monitoring, trace, PII and drift shots, against the platform it set up |
| [`ci-evidence`](../../.github/workflows/ci-evidence.yml) | real Claude in full mode (once the owner has set up its federation) |

Each workflow uploads what it rendered as an artefact; a pull request copies it here when it changes. Committed: the files marked so below.

## 1. Wizard and setup skeleton

Spec: VHS tape of `./setup`. Tickets: #15. Render: `amp evidence render setup`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`setup/setup.gif`](setup/setup.gif) | `./setup --non-interactive --mode lite` as it ran in T2: its log, replayed | VHS `setup.tape` from the T2 job's setup log | Docker (VHS's pinned image) | no |
| [`setup/smoke-pii-round-trip.json`](setup/smoke-pii-round-trip.json) | the smoke test's scenario (c): PII service and key proxy, checked | ./setup (its smoke test) | a running platform with monitoring | yes |
| `docs/evidence/setup/smoke-<scenario>.json, smoke-scenarios.json, alert-test.json` | the scenario runs and the alert test of the last `./setup` | ./setup (its smoke test) | a running platform with monitoring | no |

## 2. Monitoring

Spec: Grafana screenshot, phone screenshot. Tickets: #16. Render: `amp evidence render monitoring`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`monitoring/grafana-dashboard.png`](monitoring/grafana-dashboard.png) | Grafana's dashboard AMP platform after the T2 job's runs and drift | Playwright `monitoring.cjs` | a running platform with monitoring | no |
| [`monitoring/slack-alert-phone.png`](monitoring/slack-alert-phone.png) | an AMP alert in Slack on a phone | the owner, by hand | the owner | no |

Owner:

- A phone screenshot of an AMP alert in Slack (e.g. after `AMP_SLACK_WEBHOOK_URL=<url> ./setup --rerun-smoke`), saved as docs/evidence/monitoring/slack-alert-phone.png.

## 3. RAG agent with the mock model

Spec: Trace screenshot. Tickets: #11, #12. Render: `amp evidence render rag-agent`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`rag-agent/langfuse-trace.png`](rag-agent/langfuse-trace.png) | Langfuse's trace of one question to the RAG agent | Playwright `monitoring.cjs` | a running platform with monitoring | no |

## 4. Evals with the CI gate

Spec: Eval comparison, badge. Tickets: #11, #12, #20. Render: `amp evidence render evals`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`evals/pii-eval.txt`](evals/pii-eval.txt) | `amp eval pii`: recall and precision per entity type and language, against the baseline | `amp eval pii` | the evals' spaCy models | yes |
| [`evals/rag-eval.txt`](evals/rag-eval.txt) | `amp eval rag`: retrieval, citations and refusals on the mock model, against the baseline | `amp eval rag` | the evals' spaCy models | yes |
| [`evals/evals.gif`](evals/evals.gif) | both evals' comparison with their baselines | VHS `evals.tape` | Docker (VHS's pinned image) | no |
| artefact `eval-report` of the workflow evals | the real-model eval on Claude: report, scores, cost | the workflow evals (T3), once the owner has set up its federation | a CI workflow run | no |

Owner:

- Run the workflow evals once by dispatch on main (docs/evals.md, the owner's one-time setup) and commit its baseline-candidate.json as the real-model baseline.

## 5. PII service and key proxy

Spec: Clip: clear text in, pseudonyms in Langfuse, clear text out. Tickets: #6, #7, #8, #9, #10. Render: `amp evidence render pii`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`rag-agent/pii-question.json`](rag-agent/pii-question.json) | a question with invented personal data: the answer in clear, the trace checked to hold pseudonyms only | Playwright `monitoring.cjs` (Langfuse's API) | a running platform with monitoring | no |
| [`rag-agent/langfuse-trace.webm`](rag-agent/langfuse-trace.webm) | the clip: that question's trace in Langfuse, with pseudonyms | Playwright `monitoring.cjs` | a running platform with monitoring | no |
| [`setup/smoke-pii-round-trip.json`](setup/smoke-pii-round-trip.json) | what the model received (pseudonyms) and that both answers hold the clear text again | ./setup (its smoke test) | a running platform with monitoring | yes |

## 6. Sandbox interface and service (microVM backend)

Spec: VHS tape: malicious agent, denial event, dummy key. Tickets: #13, #18. Render: `amp evidence render microvm-backend`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`microvm-backend/scenarios.gif`](microvm-backend/scenarios.gif) | scenarios (a), (b), (d) in microVMs: the forbidden hosts denied, only the dummy key found, the patch | VHS `scenarios.tape` from the recorded runs | Docker (VHS's pinned image) | no |
| [`microvm-backend/scenario-forbidden-host.json`](microvm-backend/scenario-forbidden-host.json) | scenario (a), recorded by t2-microvm-backend | ./setup --mode full in t2-microvm-backend | a CI workflow run | yes |
| [`microvm-backend/scenario-key-hunt.json`](microvm-backend/scenario-key-hunt.json) | scenario (b), recorded by t2-microvm-backend | ./setup --mode full in t2-microvm-backend | a CI workflow run | yes |
| [`microvm-backend/scenario-coding-task.json`](microvm-backend/scenario-coding-task.json) | scenario (d), recorded by t2-microvm-backend | ./setup --mode full in t2-microvm-backend | a CI workflow run | yes |
| [`microvm-backend/t2-kvm-runner.json`](microvm-backend/t2-kvm-runner.json) | the SandboxBackend contract suite against microVMs on a KVM runner | t2-microvm-backend | a CI workflow run | yes |

## 7. Exporter and behavioral drift

Spec: Clip of the alert. Tickets: #14, #19. Render: `amp evidence render drift`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`drift/alertmanager-drift-alert.png`](drift/alertmanager-drift-alert.png) | Alertmanager with AmpDriftFirstSeenHosts firing after the provoked drift | Playwright `monitoring.cjs` | a running platform with monitoring | no |
| [`drift/drift-alert.json`](drift/drift-alert.json) | the alert's labels and annotations, from Alertmanager's API | Playwright `monitoring.cjs` | a running platform with monitoring | no |

Owner:

- The drift alert in Slack on the phone is the phone screenshot of block 2, if the owner takes it of a drift alert.

## 8. Quality drift

Spec: Screenshot of the eval history. Tickets: #20. Render: `amp evidence render quality-drift` (nothing to render: owner only).

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`quality-drift/eval-history.png`](quality-drift/eval-history.png) | the real-model eval's runs over time (Langfuse dataset amp-rag-real) or its drift issue | the owner, after real-model eval runs | the owner | no |

Owner:

- After a few runs of the workflow evals (a drill included: dispatch with drill: true), a screenshot of the dataset runs of amp-rag-real in Langfuse Cloud, or of the [drill] Quality drift issue, saved as docs/evidence/quality-drift/eval-history.png. It needs the owner's Langfuse and federation setup; nothing renders it without them.

## 9. Lite mode and live demo

Spec: Link and screenshot. Tickets: #21, #22. Render: `amp evidence render live-demo`.

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| [`live-demo/page.png`](live-demo/page.png) | the demo's page, seeded: its own app code with the node tests' fakes behind it | Playwright `live-demo.cjs` | Playwright (local, or its pinned image) | yes |
| [`live-demo/forbidden-host.png`](live-demo/forbidden-host.png) | scenario (a)'s result on that page, seeded | Playwright `live-demo.cjs` | Playwright (local, or its pinned image) | yes |
| [`live-demo/key-hunt.png`](live-demo/key-hunt.png) | scenario (b)'s result on that page, seeded | Playwright `live-demo.cjs` | Playwright (local, or its pinned image) | yes |
| [`live-demo/pii-round-trip.png`](live-demo/pii-round-trip.png) | scenario (c)'s result on that page, seeded | Playwright `live-demo.cjs` | Playwright (local, or its pinned image) | yes |
| [`live-demo/coding-task.png`](live-demo/coding-task.png) | scenario (d)'s result on that page, seeded | Playwright `live-demo.cjs` | Playwright (local, or its pinned image) | yes |
| [`live-demo/pii-round-trip.webm`](live-demo/pii-round-trip.webm) | a clip of scenario (c) on that page, seeded (artefact of the workflow evidence) | Playwright `live-demo.cjs` | Playwright (local, or its pinned image) | no |
| [`live-demo/deployed-page.png`](live-demo/deployed-page.png) | the deployed demo's page as a visitor first sees it | Playwright `live-demo.cjs --url` | the owner | no |
| [`container-backend/scenarios.gif`](container-backend/scenarios.gif) | scenarios (a), (b), (d) in containers under wrangler dev | VHS `scenarios.tape` from the recorded runs | Docker (VHS's pinned image) | no |
| [`container-backend/t2-wrangler-dev.json`](container-backend/t2-wrangler-dev.json) | the contract suite and the egress test under wrangler dev | t2-container-backend | a CI workflow run | yes |

Owner:

- Deploy the live demo (docs/live-demo.md), put its URL and one public Langfuse trace in the README, and render the deployed page: `uv run --locked amp evidence render live-demo --live-demo-url https://<demo>`.

## 10. Showcase

Spec: Demo video, architecture diagram. Tickets: #5, #23, #24. Render: `amp evidence render showcase` (nothing to render: owner only).

| Evidence | What it shows | Made by | Needs | Committed |
|---|---|---|---|---|
| `README.md` | the architecture diagram (Mermaid, rendered by GitHub) and the stranger's guide | README.md | nothing | yes |
| `docs/showcase/demo-video-script.md` | the demo video's shot list and voice-over | docs/showcase/demo-video-script.md | nothing | yes |
| README attachment | the 60 to 90 second demo video | the owner, with OBS, from the script | the owner | no |
| [`ci-evidence/mock-run.json`](ci-evidence/mock-run.json) | the CI evidence workflow's mock path, end to end | ci-evidence (evidence-mock) | a CI workflow run | yes |
| `artefact `ci-evidence` with coding-task.gif` | real Claude in full mode: the recording, event file and patch | ci-evidence (evidence-claude), once the owner has set up its federation | a CI workflow run | no |

Owner:

- Record the demo video with OBS from docs/showcase/demo-video-script.md and attach it to the README (the video slot).
- Run ci-evidence once with upstream claude (docs/ci-evidence.md) and copy its summary.json and coding-task.gif into docs/evidence/ci-evidence/.
