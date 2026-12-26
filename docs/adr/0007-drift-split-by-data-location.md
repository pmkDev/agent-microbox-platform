# ADR-0007: Drift split by data location, with a run-count baseline

- Status: accepted (maintainer decision)
- Date: 2026-12-19
- Amended: 2026-12-20, baselines computed by the exporter (below)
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

## Amendment 2026-12-20: the exporter computes the baselines, the rules only compare

"Prometheus recording rules compute per-scenario baselines" turned out not to be buildable as written. Prometheus's ranges are time-based, so a window of the last 50 runs needs one series per run; a run id as a label grows Prometheus's cardinality with every run, and Prometheus keeps no data across a restart here (no persistence), so the baseline would vanish with the pod.

- The **exporter** computes each scenario's baseline from the stored runs, which are on a volume: the newest run and the up to 50 before it, per signal (denied hosts, first-seen hosts, run duration, and the PII detection rate over those of the runs whose model calls went through the PII service), as mean, standard deviation, minimum and maximum, plus the number of runs in the baseline.
- **Prometheus's rules only compare** the newest run with those gauges, with a minimum of 20 baseline runs before any alert. Recording rules only aggregate the exporter's gauges.
- Consequences: the baselines survive Prometheus and exporter restarts and are counted in runs, as decided; the rules stay small and are tested with `promtool test rules`; the exporter rereads every stored run on each refresh, and the run store grows without bound (docs/limits.md).

Note, 2026-12-23: Prometheus keeps its data on a volume since [ticket #61](https://github.com/pmkDev/agent-microbox-platform/issues/61), for 7 days. The decision stands: the baselines are counted in runs, over more than that.

Note, 2026-12-26: since [ticket #60](https://github.com/pmkDev/agent-microbox-platform/issues/60) old runs lose their large outputs, so the run store no longer grows with those. The decision stands: the event files that the baselines need stay for ever ([limits](../limits.md)).
