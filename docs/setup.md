# Setup and teardown

Status: skeleton. `./setup` installs k3s, the platform's services so far (mock model, key proxy, PII service, RAG agent, sandbox service, exporter) and monitoring (Langfuse, Prometheus, Grafana, Alertmanager), and verifies them with the PII round trip and an alert test; full and lite mode deploy the same stack, with the fake sandbox backend. The microVM backend, Ollama and `--corpus job-radar` come in later blocks. Spec: [Setup and teardown](spec/amp.md#setup-and-teardown), [Modes, platforms and machine](spec/amp.md#modes-platforms-and-machine), user stories 1 to 12.

```sh
./setup                                   # asks for the mode
./setup --non-interactive --mode lite     # asks nothing; CI
./setup --no-monitoring                   # without Langfuse, Prometheus, Grafana, Alertmanager
AMP_SLACK_WEBHOOK_URL=https://hooks.slack.com/services/... ./setup   # alerts to Slack
./teardown
```

## What `./setup` does

Every step checks its target state first. It ends with `[already done]` when the state was there, `[done]` when it changed something, or `[ok]` for a check, and then says what now runs and how to look at it. A second run prints no `[done]`, and a run after a failure repairs.

| # | Step | Target state |
|---|---|---|
| 1 | KVM | `/dev/kvm` exists, your user is in `kvm` (in the database and in this login), and it opens read-write. Otherwise it prints the fix (`sudo usermod -aG kvm "$USER"`, then a new login or `wsl --shutdown`; on WSL2 `nestedVirtualization=true`) and offers lite mode only. |
| 2 | Machine size | Cores, RAM and free disk under `/var/lib` against the proposed minimums (full: 8 cores, 32 GB, 24 GB on WSL2, 150 GB; lite: 6 cores, 24 GB, 60 GB). On WSL2 it prints the `.wslconfig` lines. Below the lite minimum it stops, unless `--allow-undersized`. |
| 3 | Tools | `curl`, `tar`, `gzip`, `sha256sum`, `base64`, `git`, `docker` with a running daemon, `sudo` unless root, and systemd as init when k3s must be installed. |
| 4 | Mode | `--mode`, else the last run's mode, else asked (full when KVM works). Full mode without KVM stops with the fix. |
| 4a | Monitoring | On, unless `--no-monitoring` (small machines); `--monitoring` turns it on again; else the last run's choice. |
| 5 | Pinned tools | helm, helmfile and the helm-diff plugin at the versions and SHA-256 in [`deploy/pins.env`](../deploy/pins.env), into the state directory. |
| 6 | k3s | k3s at the pinned version, with its install script checked against its pinned SHA-256; no Traefik and no ServiceLB, because AMP exposes nothing. A k3s that was already there is used and left in place by teardown. Then a private copy of the kubeconfig, and the node Ready. |
| 7 | Images | Each AMP image, tagged `src-<digest of the sources it is built from>`, built with docker if needed and imported into k3s. No registry, nothing pushed. |
| 8 | Namespaces | `amp`, `amp-runs` and `amp-monitoring` from [`deploy/namespaces.yaml`](../deploy/namespaces.yaml), enforcing the restricted Pod Security Standard. |
| 9 | Placeholder secrets | `amp/amp-model-credential` (the key proxy's credential) with `dummy-secret-0000` and `amp/amp-rag-postgres` (the RAG agent's Postgres password) with `dummy-postgres-0000`, never overwritten. |
| 9a | Monitoring secrets | With monitoring: `amp-monitoring/amp-langfuse` (Langfuse's salt, encryption key, NextAuth secret, project keys, admin password, and its stores' passwords), `amp/amp-langfuse-keys` (the RAG agent's copy of the project keys), `amp-monitoring/amp-grafana-admin`, all generated on this machine and never overwritten; and `amp-monitoring/amp-slack-webhook` (see [Alerts to Slack](#alerts-to-slack)). |
| 10 | Platform | `helmfile diff`, then one `helmfile apply` of [`deploy/helmfile.yaml`](../deploy/helmfile.yaml) if anything differs (`helmfile sync` when a release's last upgrade failed). |
| 11 | Smoke test | Scenario (c), the PII round trip, as `helm test amp-smoke`; the result goes to [`docs/evidence/setup/smoke-pii-round-trip.json`](evidence/setup/smoke-pii-round-trip.json). Skipped when it already passed for the same mode, k3s, images and `deploy/` (`--rerun-smoke` forces it). |
| 11a | Alert test | With monitoring: `amp alert test` as `helm test amp-monitoring`, next to Alertmanager; the result goes to [`docs/evidence/setup/alert-test.json`](evidence/setup/alert-test.json). With a webhook the alert must be delivered, with the placeholder it must be routed to the Slack receiver and attempted. Skipped when it already passed for the same mode, k3s, images, `deploy/` and webhook URL (`--rerun-smoke` forces it). |
| 12 | No real key | [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh): every Opaque Secret value in `amp` and `amp-runs` is a `dummy-…` (except the generated Langfuse project keys in `amp/amp-langfuse-keys`, which must have the shape `pk-lf-<uuid>` and `sk-lf-<uuid>`), and nothing shaped like an Anthropic key is in any Secret, ConfigMap, Helm release record or pod spec of the cluster. |

Namespaces and the placeholder secrets come before `helmfile apply`, not after it as the spec lists them: the key proxy and Postgres cannot start without them, and a secret value must not pass through Helm, whose release records store every value they render.

### State on the machine

Everything setup creates outside the cluster and this checkout is under `${XDG_STATE_HOME:-~/.local/state}/amp` (`AMP_STATE_DIR` overrides it): the pinned tools, Helm's own directories, the kubeconfig (mode 0600), the chosen mode and monitoring choice, the list of images setup built, the markers that setup installed k3s and the Prometheus operator's CRDs, and the logs of the last `helmfile`, smoke and alert test runs. The kubeconfig k3s writes stays root-only.

### What `./teardown` does

1. If setup installed k3s, `k3s-uninstall.sh`, which removes every release, image and volume with it. If k3s was there before, `helmfile destroy`, the three namespaces (with the secrets setup created), the Prometheus operator's CRDs if setup installed them (Helm never deletes CRDs), and AMP's images in k3s; k3s stays.
2. The images setup built with docker. Docker's build cache is docker's own (`docker builder prune`).
3. The state directory.
4. A check that nothing is left: no state directory, no `localhost/amp/*` docker image, and no k3s binary, unit or data (when setup installed it) or no AMP namespace, cluster role or image in the remaining k3s.

Evidence in `docs/evidence/` is part of the repository and stays.

## Charts

One chart per AMP service under [`deploy/charts/`](../deploy/charts/) and one helmfile release each, instead of one umbrella chart. A release is diffed, upgraded and rolled back on its own, `helmfile apply` touches only what changed, and the credential path (the key proxy's chart) stays small enough to review in one sitting. The RAG agent was added this way: one chart, one release, and Postgres with pgvector as a third-party release.

| Release | Chart | What it deploys |
|---|---|---|
| `amp-base` | `amp-base` | Default deny (ingress and egress) and cluster DNS for both namespaces, the `forwarder` service account in `amp-runs`, and run pods' egress to the PII service. |
| `amp-mock-model` | `amp-mock-model` | The mock model, the key proxy's upstream. As a service it echoes messages that start with `Echo: `. |
| `amp-key-proxy` | `amp-key-proxy` | The key proxy, its configuration, and the credential mounted from `amp-model-credential`. |
| `amp-pii-redis` | `cloudpirates/redis` 0.42.6 | Redis for the pseudonym mapping: one instance, no persistence, no password. |
| `amp-pii-service` | `amp-pii-service` | The PII service, a cluster role that can only create TokenReviews, and the policy that closes its Redis to everyone else. |
| `amp-rag-postgres` | `cloudpirates/postgres` 0.24.1 | Postgres with pgvector (the image CI pins), no persistence: the RAG agent ingests the corpus at every start. |
| `amp-rag-agent` | `amp-rag-agent` | The RAG agent with its own service account (the PII service's `--rag-agent-account`) and a projected token; its DSN is put together in the pod from the dummy password, and the policy that closes Postgres to everyone else. |
| `amp-sandbox-service` | `amp-sandbox-service` | The sandbox service with the fake backend and the reviewed agent definitions ([`agents.toml`](../deploy/charts/amp-sandbox-service/agents.toml)). |
| `amp-exporter` | `amp-exporter` | The exporter, with an empty run store until MinIO arrives. |
| `amp-smoke` | `amp-smoke` | The scenario pods, as Helm tests, and a ConfigMap naming them and their image. |

With monitoring, in namespace `amp-monitoring` (helmfile `condition: monitoring.enabled`):

| Release | Chart | What it deploys |
|---|---|---|
| `amp-monitoring-base` | `amp-monitoring-base` | The namespace's default deny and each component's traffic, and the Grafana dashboard ConfigMap (JSON under [`dashboards/`](../deploy/charts/amp-monitoring-base/dashboards/)). |
| `amp-prometheus-stack` | `prometheus-community/kube-prometheus-stack` 96.2.2 | The Prometheus operator and its CRDs, Prometheus, Alertmanager with the Slack receiver, Grafana. No node exporter, kube-state-metrics, cluster scraping or default rules and dashboards. |
| `amp-langfuse-postgres`, `amp-langfuse-redis`, `amp-langfuse-minio` | `cloudpirates/postgres` 0.24.1, `cloudpirates/redis` 0.42.6, `cloudpirates/minio` 0.14.0 | Langfuse's stores, no persistence. |
| `amp-langfuse-clickhouse` | `amp-clickhouse` | Single-node ClickHouse for Langfuse (the official chart deploys ClickHouse only through the ClickHouse operator, which needs cert-manager). |
| `amp-langfuse` | `langfuse/langfuse` 2.4.1 (Langfuse 4.98.0) | Langfuse web and worker, its bundled stores off, initialized headless with the project `amp-local` and its keys. |
| `amp-monitoring` | `amp-monitoring` | ServiceMonitors for the PII service, the exporter and the RAG agent, AMP's alert rules, and `amp alert test` as a Helm test. |

AMP's own images are referenced as `localhost/amp/<name>:<tag>` with `imagePullPolicy: Never`, so the cluster runs exactly what setup imported and never pulls a look-alike. When images are published to GHCR (signed, pinned by digest), `image.digest` takes over. Third-party charts are pinned by version and their images by digest in the chart. Every pod runs as UID 65532 with a read-only root filesystem, no capabilities, no privilege escalation and the runtime's default seccomp profile.

### Network

| Pods | Ingress from | Egress to |
|---|---|---|
| run pods (`amp-runs`, `app.kubernetes.io/component=run`) | nobody | the PII service |
| PII service | run pods, the RAG agent | the key proxy, its Redis, the API server (TokenReview) |
| RAG agent | nobody (a port-forward) | the PII service, its Postgres |
| its Postgres | the RAG agent | nothing |
| its Redis | the PII service | nothing |
| key proxy | the PII service | its upstream (the mock model; values `upstream.egress` for Ollama or Anthropic) |
| mock model | the key proxy | nothing |
| sandbox service, exporter | nobody (the CLI comes through a port-forward); with monitoring, Prometheus on the exporter's metrics port | nothing |
| PII service and RAG agent metrics ports | with monitoring, Prometheus | |
| RAG agent, with monitoring | | also Langfuse's web server |
| Prometheus (`amp-monitoring`) | Grafana | AMP's metrics ports, Alertmanager, the API server (service discovery) |
| Alertmanager | Prometheus, Grafana, alert test pods | HTTPS (443) outside the cluster and the private ranges (the Slack webhook), and pods labelled `amp.pmkdev.github.io/alert-receiver=true` |
| Grafana | nobody (a port-forward) | Prometheus, Alertmanager |
| Prometheus operator | nobody | the API server |
| Langfuse web | the RAG agent (and a port-forward) | its Postgres, Redis, ClickHouse, MinIO |
| Langfuse worker | nobody | its Postgres, Redis, ClickHouse, MinIO |
| its Postgres, Redis, ClickHouse, MinIO | Langfuse web and worker (MinIO also its bucket-init Job) | nothing |

Every pod also reaches cluster DNS. The API server rule names its real address, because a NetworkPolicy sees the address behind the `kubernetes` Service; setup reads it from the cluster and passes it as a state value. [`deploy/check-network-policies.sh`](../deploy/check-network-policies.sh) proves the table with probe pods that wear each component's labels.

## Monitoring

Spec: [Drift and alerts](spec/amp.md#drift-and-alerts), user stories 58 and 63; [ADR-0007](adr/0007-drift-split-by-data-location.md). Everything runs in namespace `amp-monitoring` and is reached through port-forwards (`./setup` prints the commands):

```sh
export KUBECONFIG=~/.local/state/amp/kubeconfig
k3s kubectl port-forward --namespace amp-monitoring svc/amp-grafana 3001:80             # Grafana
k3s kubectl port-forward --namespace amp-monitoring svc/amp-langfuse-web 3000:3000      # Langfuse
k3s kubectl port-forward --namespace amp-monitoring svc/amp-prom-prometheus 9090:9090   # Prometheus
k3s kubectl port-forward --namespace amp-monitoring svc/amp-prom-alertmanager 9093:9093 # Alertmanager
k3s kubectl get secret --namespace amp-monitoring amp-grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
k3s kubectl get secret --namespace amp-monitoring amp-langfuse -o jsonpath='{.data.admin-password}' | base64 -d
```

- **Langfuse** (self-hosted, the official chart): Grafana's user is `admin`, Langfuse's `admin@amp.localhost`. The RAG agent sends every question's trace to the project `amp-local` with the keys from `amp/amp-langfuse-keys`; without monitoring it traces nothing.
- **Metrics.** Prometheus scrapes the PII service (detections per entity type, refusals), the exporter (runs, denials, durations, secret violations) and the RAG agent (model-path latency and errors by status, answers and refusals; `amp_rag_model_call_seconds`, `amp_rag_model_call_errors_total`, `amp_rag_answers_total`). The key proxy exposes no metrics yet ([limits](limits.md#monitoring-limits)).
- **Dashboard.** "AMP platform" in Grafana's folder AMP: model-path latency and errors, PII detections per type, sandbox runs and denials, scrape targets. It is code: [`amp-platform.json`](../deploy/charts/amp-monitoring-base/dashboards/amp-platform.json), provisioned read-only.
- **Alert rules** ([`prometheusrule.yaml`](../deploy/charts/amp-monitoring/templates/prometheusrule.yaml)): a service not scraped for 5 minutes, model-path errors, a secret violation. Behavioral drift rules come with block 7.

### Alerts to Slack

Alertmanager's native Slack receiver posts every alert to one incoming webhook, read from the Secret `amp-monitoring/amp-slack-webhook` (key `url`) each time it sends. `./setup` writes it from `AMP_SLACK_WEBHOOK_URL`, or asks for it once when run interactively; without one it writes a placeholder (`http://127.0.0.1:9/…`), so alerts stay in Alertmanager and nothing leaves the machine. The URL is never in the repository, a Helm value or a release record. To set or change it later: `AMP_SLACK_WEBHOOK_URL=<url> ./setup`, which also reruns the alert test.

`amp alert test` fires a synthetic alert (`AmpAlertTest`, severity `info`, a fresh `amp_test_id`) through Alertmanager's API and checks that it is routed to the `slack` receiver and that Alertmanager's Slack integration sent it successfully. By hand: port-forward Alertmanager, then `uv run amp alert test`.

### Resources

Requests and limits of the monitoring pods, sized for a developer machine:

| Pods | CPU request | Memory request | Memory limit |
|---|---|---|---|
| Prometheus (with its config reloader) | 110m | 272 Mi | 1 Gi + 64 Mi |
| Alertmanager (with its config reloader) | 20m | 48 Mi | 128 Mi + 64 Mi |
| Grafana | 50m | 128 Mi | 512 Mi |
| Prometheus operator | 20m | 64 Mi | 256 Mi |
| Langfuse web, worker | 200m | 896 Mi | 2.5 Gi |
| ClickHouse | 100m | 512 Mi | 1.5 Gi |
| Postgres, Redis, MinIO | 150m | 320 Mi | 1.25 Gi |
| **Total** | **650m** | **2.2 Gi** | **7.3 Gi** |

The images add about 1.6 GB to download (Grafana 0.5 GB, ClickHouse 0.3 GB, Langfuse web and worker 0.45 GB). `--no-monitoring` skips all of it.

## The smoke test

`amp run pii-round-trip` (`packages/amp-cli/src/amp_cli/scenarios.py`) runs in a pod with the forwarder's service account and a projected token for the audience `amp-pii-service`, so the PII service authenticates it with TokenReview exactly as it will a run's forwarder. It sends one message with invented PII (names, an e-mail address, a phone number, an IBAN), once as JSON and once streamed, through PII service and key proxy to the mock model. The mock's echo carries what the model received, base64-encoded, which re-identification cannot touch. The scenario passes when the model received pseudonyms of every planted type and no planted value, when both answers hold every planted value again, and when the pseudonyms are the same in both calls of the session. The evidence holds the checks and the model's view with the pseudonyms' random tags blanked out, so it changes only when the platform does.

## T2 in CI

[`.github/workflows/t2-setup.yml`](../.github/workflows/t2-setup.yml) runs on a GitHub-hosted runner (4 vCPUs, 16 GB): `./setup --non-interactive --mode lite --allow-undersized` (k3s, image builds and imports, the platform with the full monitoring stack, the smoke test, the alert test against the placeholder), uploads the evidence, starts a webhook stub in Slack's place ([`alert-webhook-stub.yaml`](../.github/t2/alert-webhook-stub.yaml)) and runs `./setup` with `AMP_SLACK_WEBHOOK_URL` pointing at it, which must deliver the test alert to the stub; asks the RAG agent one question and checks that Langfuse holds its trace, that Prometheus scrapes the three services and saw the model call, and that Grafana serves the dashboard; runs `./setup` again and fails on any `[done]`, proves the NetworkPolicies (monitoring's too), proves that the no-real-key check catches a planted non-dummy value and a planted key-shaped value, runs `./teardown` twice and checks that nothing is left on the runner.

## Limits

- Images are built on the machine, so docker is needed in both modes until AMP's images are published.
- Pins with a SHA-256 (`deploy/pins.env`, the k3s install script) need the new SHA-256 by hand when Renovate raises the version.
- New pods are unfiltered for a few seconds, and the key proxy can reach cluster DNS: see [limits](limits.md#network-limits).
- The machine minimums are the spec's proposals until block 1 measures them.
- Monitoring keeps no data across pod restarts, and the key proxy has no metrics: see [limits](limits.md#monitoring-limits).
