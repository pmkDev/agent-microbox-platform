# ADR-0007: Drift split by data location, with a run-count baseline

- Status: accepted (owner decision, Philipp)
- Date: 2026-12-19
- Spec: [Drift and alerts](../spec/amp.md#drift-and-alerts)

## Context

AMP's data lives in three places: run events and metrics in the local cluster, real-model eval results in CI, and live-demo spend on Cloudflare. The local cluster runs on a developer machine that is often off, so it cannot watch CI or Cloudflare, and a calendar baseline would mislead.

Rejected: a 7-day baseline for behavioral drift. On a machine that is off for days, the window holds too few runs, or none.

## Decision

- **Behavioral drift is local.** Prometheus recording rules compute per-scenario baselines over the last 50 runs: denied hosts, first-seen hosts, run duration and PII detection rate. Alertmanager rules fire on deviation. Seeded smoke-test runs fill the baseline.
- **Quality drift lives in CI.** The weekly real-model eval compares with the committed baseline. A drop beyond tolerance opens or updates a GitHub issue and posts to Slack.
- **Live-demo alerts** come from a scheduled Cloudflare Worker, on spend and kill-switch trips.
- **One channel: Slack**, through an incoming webhook that can post to one channel only. Alertmanager uses its native Slack receiver; GitHub Actions and the Worker post over HTTPS.
- The webhook URL is kept in a GitHub `alerts` environment, a Kubernetes Secret and a Cloudflare secret, never in the repository.

## Consequences

- No behavioral drift alerts while the machine is off; the README states this limit.
- Prometheus ranges are time-based, so the run-count window must be built from per-run series; block 7 proves it with a provoked drift.
- Each alert source is tested where its data lives, and all of them reach one phone.
