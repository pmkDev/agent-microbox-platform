# Setup and teardown

`./setup` installs k3s, the platform's services (mock model, key proxy, PII service, RAG agent, sandbox service, exporter) and monitoring (Langfuse, Prometheus, Grafana, Alertmanager), and verifies them with the PII round trip, one stored run of every catalog scenario and an alert test; full and lite mode deploy the same stack and differ in the sandbox backend: lite mode runs the [container backend](container-backend.md) under `wrangler dev` on this machine, behind host firewall rules, and adds checked runs of scenarios (a), (b) and (d) to the smoke test; full mode runs the [microVM backend](microvm-backend.md): agent-microbox in one Kubernetes Job per run (a second one for a repository's checks), with the forwarder and `/dev/kvm` through a device plugin, and adds checked runs of scenarios (a), (b) and (d) to the smoke test too. With an NVIDIA GPU, Ollama on the host can replace the mock model as the key proxy's upstream ([The Ollama option](#the-ollama-option)).  Spec: [Setup and teardown](spec/amp.md#setup-and-teardown), [Modes, platforms and machine](spec/amp.md#modes-platforms-and-machine), user stories 1 to 12.

```sh
./setup                                   # asks for the mode
./setup --non-interactive --mode lite     # asks nothing; CI
./setup --upstream ollama                 # Ollama on the GPU as the model upstream
./setup --keep-outputs forever            # never delete old runs' patches and logs (default: after 90 days)
./setup --no-monitoring                   # without Langfuse, Prometheus, Grafana, Alertmanager
AMP_SLACK_WEBHOOK_URL=https://hooks.slack.com/services/... ./setup   # alerts to Slack
./teardown
```

## Before you start

You need no API key and no account. Supported: Windows 11 with WSL2, and native Linux on x86_64. macOS is not supported.

**Machine.** `./setup` checks cores, RAM and free disk before it installs anything, and stops below the minimum for lite mode (6 cores, 24 GB RAM, 60 GB free under `/var/lib`); full mode wants 8 cores, 32 GB (24 GB given to WSL2) and 150 GB. These are the spec's proposals, not yet measured on a fresh machine. On a smaller machine `--allow-undersized` continues with a warning, as CI's 4-core, 16 GB runners do.

**Time.** On a GitHub-hosted runner `./setup` takes about 5 minutes in lite mode with monitoring and about 7 in full mode, image builds included; full mode also downloads the box images and toolchains for its image store once (about 950 MB). A fresh machine also downloads k3s, the base images and the monitoring stack (about 1.6 GB for monitoring alone) and builds AMP's images on its own CPU.

### Windows 11 with WSL2

In PowerShell:

```powershell
wsl --install -d Ubuntu-24.04
```

In `%UserProfile%\.wslconfig` on Windows (memory and processors for full mode; `nestedVirtualization` gives WSL2 `/dev/kvm`):

```ini
[wsl2]
memory=24GB
processors=8
nestedVirtualization=true
```

In Ubuntu, `/etc/wsl.conf` (k3s needs systemd):

```ini
[boot]
systemd=true
```

Then `wsl --shutdown` in PowerShell, start Ubuntu again, turn on [AppArmor](#apparmor-in-wsl2) for full mode, and continue as on Linux. Without nested virtualization, or on a CPU without it, `./setup` offers lite mode only and says why.

#### AppArmor in WSL2

Full mode also needs AppArmor: the run pods ask for the container runtime's default profile ([ADR-0011](adr/0011-kvm-device-plugin-runtime-default-profiles.md)), and Kubernetes rejects them on a host without it. The WSL2 kernel has AppArmor built in but starts SELinux before it, and only one of the two can be active. These steps turn AppArmor on (done on 2026-12-25 with kernel 6.18.33.1 and Ubuntu 24.04; Microsoft documents the kernel option, not this use of it):

1. In Ubuntu, install its tools and have securityfs mounted at every start:

   ```sh
   sudo apt-get install -y apparmor
   echo 'none /sys/kernel/security securityfs defaults,nofail 0 0' | sudo tee -a /etc/fstab
   ```

2. In Ubuntu, read the kernel's list of security modules with `zcat /proc/config.gz | grep CONFIG_LSM=`. In `%UserProfile%\.wslconfig`, under `[wsl2]`, set the same list with `apparmor` before `selinux`:

   ```ini
   kernelCommandLine=lsm=landlock,lockdown,yama,loadpin,safesetid,integrity,apparmor,selinux,tomoyo
   ```

3. `wsl --shutdown` in PowerShell, which ends everything that runs in any WSL distribution. Start Ubuntu again: `cat /sys/module/apparmor/parameters/enabled` says `Y`, and `/sys/kernel/security/apparmor` exists.

The option holds for every WSL2 distribution of this Windows user, and Docker then uses AppArmor too. To undo it, remove both lines and run `wsl --shutdown`.

#### A clock that jumps in WSL2

WSL2 sets its clock by Windows', and Ubuntu 24.04 also runs `systemd-timesyncd`, which sets it by a time server on the internet. When Windows' time is off, the two can work against each other: the clock drifts one way and jumps back about every half minute. The [run log](run-interface.md#programs-and-their-tool-calls) then marks programs with `clocks_differ` instead of naming their tool call ([limits](limits.md#run-log-limits)).

In Ubuntu, `timedatectl timesync-status` shows how far the clock is from the time server's. `systemd-timesyncd` sets the clock in one jump from an `Offset` of 0.4 s on, and asks again after 32 s while it is more than 0.2 s. The command shows the last answer, so look a few times, more than half a minute apart. If `Offset` is 0.4 s or more again and again, leave the clock to Windows, as [Ubuntu suggests](https://ubuntu.com/wsl/docs/stable/explanation/time-sync/) (not tried here while a clock was jumping):

```sh
sudo systemctl disable --now systemd-timesyncd
```

All WSL2 distributions share one clock, so do this in each one that runs `systemd-timesyncd`. The clock is then as right as Windows', so let Windows synchronize its time (Settings, Time & language, Date & time). To undo it: `sudo systemctl enable --now systemd-timesyncd`.

### Linux, and Ubuntu in WSL2

1. **Docker Engine** with a running daemon and your user in the `docker` group ([install](https://docs.docker.com/engine/install/)): `./setup` builds AMP's images with it. CI runs `./setup` with Docker Engine; Docker Desktop's WSL integration is untested.
2. **KVM, for full mode:** your user in the `kvm` group (`sudo usermod -aG kvm "$USER"`, then log in again; on WSL2 `wsl --shutdown`), and **AppArmor**, which Ubuntu has on by default, but [not in WSL2](#apparmor-in-wsl2).
3. **Node.js 22 with npm, for lite mode:** it runs the container backend's Worker under `wrangler dev`.
4. `curl`, `tar`, `gzip`, `git` and `sudo`. `./setup` names anything missing before it installs anything.
5. **[uv](https://docs.astral.sh/uv/)**, for the `amp` CLI that drives the scenarios and evals.

### Reaching the monitoring

Grafana on port 3001 (user `admin`) and Langfuse on 3000 (user `admin@amp.localhost`), with the passwords `./setup` generated:

```sh
k3s kubectl port-forward --namespace amp-monitoring svc/amp-grafana 3001:80 &
k3s kubectl port-forward --namespace amp-monitoring svc/amp-langfuse-web 3000:3000 &
k3s kubectl get secret --namespace amp-monitoring amp-grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
k3s kubectl get secret --namespace amp-monitoring amp-langfuse -o jsonpath='{.data.admin-password}' | base64 -d
```

## What `./setup` does

Every step checks its target state first. It ends with `[already done]` when the state was there, `[done]` when it changed something, or `[ok]` for a check, and then says what now runs and how to look at it. A second run prints no `[done]`, and a run after a failure repairs.

| # | Step | Target state |
|---|---|---|
| 0 | What is installed | When a k3s answers: stops while [real Claude](real-claude.md) is the upstream, and when it does not remember [how long outputs are kept](#how-long-outputs-are-kept) and the installed release has another time than 90 days. It reads this with the kubeconfig in its state directory, else with k3s's own (`sudo`). |
| 1 | KVM and AppArmor | `/dev/kvm` exists and opens read-write for you (through the `kvm` group, in the database and in this login, or because it is world-writable as on CI runners). Otherwise it prints the fix (`sudo usermod -aG kvm "$USER"`, then a new login or `wsl --shutdown`; on WSL2 `nestedVirtualization=true`) and offers lite mode only. The same without AppArmor (enabled in the kernel, securityfs mounted, `apparmor_parser` installed), which the run pods require: [AppArmor in WSL2](#apparmor-in-wsl2). |
| 2 | Machine size | Cores, RAM and free disk under `/var/lib` against the proposed minimums (full: 8 cores, 32 GB, 24 GB on WSL2, 150 GB; lite: 6 cores, 24 GB, 60 GB). On WSL2 it prints the `.wslconfig` lines. Below the lite minimum it stops, unless `--allow-undersized`. |
| 3 | Tools | `curl`, `tar`, `gzip`, `sha256sum`, `base64`, `git`, `docker` with a running daemon, `sudo` unless root, and systemd as init when k3s must be installed. `--upstream ollama` also needs `zstd` when Ollama is not installed yet (checked in step 4b). Lite mode also needs Node.js 22 with npm (checked after the mode is known). |
| 4 | Mode | `--mode`, else the last run's mode, else asked (full when KVM and AppArmor work). Full mode without them stops with the fix. |
| 4b | Model upstream | `--upstream mock\|ollama`, else the last run's, else asked when `nvidia-smi` finds an NVIDIA GPU, else `mock`. `ollama` without a GPU stops. |
| 4c | Monitoring | On, unless `--no-monitoring` (small machines); `--monitoring` turns it on again; else the last run's choice. |
| 5 | Pinned tools | helm, helmfile and the helm-diff plugin at the versions and SHA-256 in [`deploy/pins.env`](../deploy/pins.env), into the state directory. |
| 6 | k3s | k3s at the pinned version, with its install script checked against its pinned SHA-256; no Traefik and no ServiceLB, because AMP exposes nothing. A k3s that was already there is used and left in place by teardown. Then a private copy of the kubeconfig, and the node Ready. |
| 6a | Old runs | How long a run's patch, log and check output are kept: `--keep-outputs`, else the last run's choice, else 90 days, unless the installed release has another time: then setup stops. This is checked before anything changes, and here again for a k3s that only answers now. See [How long outputs are kept](#how-long-outputs-are-kept). |
| 6b | Ollama | Only with `--upstream ollama`: Ollama installed (only if missing) and at least 0.14.0, configured to listen only on k3s's pod-network bridge, answering there and not at the node address, with the pinned model pulled. With `mock`, setup's Ollama configuration is removed if an earlier run made it. See [The Ollama option](#the-ollama-option). |
| 7 | Images | Each AMP image, tagged `src-<digest of the sources it is built from>`, built with docker if needed, up to four at the same time, and imported into k3s ([`deploy/images.sh`](../deploy/images.sh)). Where lite mode's host firewall is already in place, the build steps run in the machine's own network instead of on Docker's bridge, because the firewall closes a DNS server with a private address to that bridge ([limits](limits.md#lite-mode-limits)). A build that fails stops the others; setup names its image, shows the end of its log and keeps the whole log as `build-<image>.log` in its state directory. No registry, nothing pushed: setup builds from this checkout and does not pull the [published images](#published-images). Full mode adds the forwarder and the microVM run image (microbox v0.4.0, its signature checked with cosign while it is built; `msb` 0.8.7 checked against its SHA-256; cosign built from source with a pinned Go toolchain). |
| 8 | Namespaces | `amp`, `amp-runs` and `amp-monitoring` from [`deploy/namespaces.yaml`](../deploy/namespaces.yaml), enforcing the restricted Pod Security Standard. |
| 9 | Dummy secrets | `amp/amp-model-credential` (the key proxy's credential) with `dummy-secret-0000` and `amp/amp-rag-postgres` (the RAG agent's Postgres password) with `dummy-postgres-0000`, never overwritten. In full mode the forwarder's TLS certificate for `host.microsandbox.internal` (Secret `amp-runs/amp-forwarder-tls`, type `kubernetes.io/tls`) and its CA (ConfigMap `amp-runs/amp-forwarder-ca`), made with openssl; the CA's key is deleted right after signing ([`deploy/microvm.sh`](../deploy/microvm.sh)). |
| 9 | Hand-over storage | The directory `/var/lib/amp-handover`, through which in full mode a run's repository gets into its run pod; in both modes a handed-over repository waits there, and the [package fetch](container-backend.md#packages) leaves there what it downloaded: written by the sandbox service's UID, readable by the run pods' group, closed to everyone else ([microVM backend](microvm-backend.md#the-hand-over-storage)). |
| 9 | Image store (full mode) | The directory `/var/lib/amp-image-store`, made with `sudo`, owned by the runner's UID. After step 10 a Job from the CronJob `amp-runs/amp-image-store` fills it with the box images and toolchains and deletes what is no longer named ([microVM backend](microvm-backend.md#the-image-store)). |
| 9a | Monitoring secrets | With monitoring: `amp-monitoring/amp-langfuse` (Langfuse's salt, encryption key, NextAuth secret, project keys, admin password, and its stores' passwords), `amp/amp-langfuse-keys` (the RAG agent's and the PII service's copy of the project keys), `amp-monitoring/amp-grafana-admin`, all generated on this machine and never overwritten; and `amp-monitoring/amp-slack-webhook` (see [Alerts to Slack](#alerts-to-slack)). Before generating one, setup stops when a volume written with an earlier one is still there. A Postgres or Grafana from before monitoring's data was on volumes is deleted here and created anew in step 10. |
| 9b | Corpus | The invented corpus in the RAG agent's image, unless `--corpus job-radar=<snapshot.json>`: then the snapshot is imported into `local/corpus/` and the ConfigMap `amp/amp-rag-corpus` ([below](#a-job-radar-corpus)). Without the flag, a ConfigMap of an earlier import is removed after step 10 and the invented corpus is used again. |
| 9c | Container backend (lite mode) | [`deploy/lite.sh`](../deploy/lite.sh): the Worker's pinned packages (`npm ci` in `workers/sandbox`, redone when its lock changes); the signatures of agent-microbox's toolchains, which are built into the sandbox image (about 557 MB to download), checked with a pinned `cosign`, again only when a digest, `cosign` or the expected signer changes; the `amp-lite-model` container of an older lite mode removed, if there is one; the Worker's two tokens, generated once (32 random bytes each) into `amp/amp-sandbox-worker-token` (the sandbox service's token for the Worker) and `amp/amp-pii-worker-token` (the Worker's token for the PII service), a Secret holding anything else (the old dummy) replaced; both in `lite/worker.env` in the state directory (mode 0600) for `wrangler dev`; the host firewall for the sandboxes' network ([`deploy/lite-firewall.sh`](../deploy/lite-firewall.sh), rules tagged `amp-lite` in `INPUT` and `DOCKER-USER`, and with IPv6 in `ip6tables`' `INPUT`; without them the Worker does not start, see [lite mode limits](limits.md#lite-mode-limits)). |
| 10 | Platform | `helmfile diff`, then one `helmfile apply` of [`deploy/helmfile.yaml`](../deploy/helmfile.yaml) if anything differs (`helmfile sync` when a release's last upgrade failed). Full mode passes the sandbox backend `microvm` and the GID that owns `/dev/kvm`, then waits until the node offers `devic.es/kvm`. Lite mode passes the backend `container`, whether this machine has AppArmor (for the package fetch's pods), the Worker's address and a SHA-256 prefix of its tokens (never a token), which restarts the sandbox service and the PII service when a token changes. Both modes pass the checkout's commit, which every run records as part of its [factory state](run-interface.md#factory-state). A new commit, even one that changes only docs, therefore restarts the sandbox service, which ends the runs that are going on. |
| 10a | Monitoring's data | With monitoring: Langfuse's web and worker restarted when they are older than a store's volume, so that they migrate and initialize it, and waited for; then the TTL of 90 days on Langfuse's ClickHouse tables, and on its MinIO bucket the expiry of 90 days and the hard quota ([monitoring's data](#monitorings-data)). |
| 10b | Worker (lite mode) | The Worker under `wrangler dev` in the background on k3s's `cni0` address, port 8787, which only pods and this machine reach; after the platform, because it sends every sandbox model call to the PII service's ClusterIP, which it reads now ([ADR-0014](adr/0014-lite-mode-worker-calls-the-pii-service.md)). Its secrets come from `lite/worker.env` (`--env-file`), only the PII service's URL is on its command line; it runs without proxy variables, next to the guard that seals each sandbox's egress sidecar ([ADR-0016](adr/0016-seal-each-sandbox-inside-its-sidecars-namespace.md)). Restarted when anything under `workers/sandbox`, the guard, its address, the PII service's URL or a token changes, or the guard no longer runs. |
| 11 | Smoke test | Scenario (c), the PII round trip, as `helm test amp-smoke`; the result goes to [`docs/evidence/setup/smoke-pii-round-trip.json`](evidence/setup/smoke-pii-round-trip.json). Skipped when it already passed for the same mode, k3s, images and `deploy/` (`--rerun-smoke` forces it). With Ollama, whose answers have no echo to check, one model call through PII service and key proxy instead (below). |
| 11 | Scenario runs | On every setup run: one run of each catalog scenario (`forbidden-host`, `key-hunt`, `pii-round-trip`, `coding-task`) through the sandbox service, with `amp run --scenario <name>` in AMP's CLI image (`docker run --network host`) against a port-forward, since the sandbox service admits no in-cluster caller. The backend is the fake one, the container backend in lite mode, the microVM backend in full mode (with the `scripted` agent definition, whose image `microbox-base` is smaller than Claude Code's): each task acts out its scenario (a denied host, a look for the key, a patch), and none calls the model. The stored runs fill the exporter's drift baselines ("Seeded smoke-test runs fill the baseline", [ADR-0007](adr/0007-drift-split-by-data-location.md)): each setup run adds one per scenario, so a scenario's drift alerts start after its 21st run. Reported as `[ok]`, not `[done]`: adding runs is the step's purpose, not a change of the deployment. The runs go to [`docs/evidence/setup/smoke-scenarios.json`](evidence/setup/smoke-scenarios.json). |
| 11a | Alert test | With monitoring: `amp alert test` as `helm test amp-monitoring`, next to Alertmanager; the result goes to [`docs/evidence/setup/alert-test.json`](evidence/setup/alert-test.json). With a webhook the alert must be delivered, with the placeholder it must be routed to the Slack receiver and attempted. Skipped when it already passed for the same mode, k3s, images, `deploy/` and webhook URL (`--rerun-smoke` forces it). |
| 11b | Sandbox scenarios | (a) `forbidden-host`, (b) `key-hunt` and (d) `coding-task`: `amp run <scenario>` from the CLI image on this machine, through a port-forward to the sandbox service, which runs them with the container backend (lite mode) or the microVM backend (full mode); results to `docs/evidence/setup/smoke-<scenario>.json`. Skipped like step 11, and in lite mode also when `workers/sandbox` is unchanged. |
| 12 | No real key | [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh): every Opaque Secret value in `amp` and `amp-runs` is a `dummy-…` (except the generated Langfuse project keys in `amp/amp-langfuse-keys`, which must have the shape `pk-lf-<uuid>` and `sk-lf-<uuid>`), and nothing shaped like an Anthropic key is in any Secret, ConfigMap, Helm release record or pod spec of the cluster. |

Namespaces and the dummy secrets come before `helmfile apply`, not after it as the spec lists them: the key proxy and Postgres cannot start without them, and a secret value must not pass through Helm, whose release records store every value they render.

### After an interrupted `./setup`

Run it again. One case needs a command first: when helm itself was killed in the middle of a change (`kill -9`, `wsl --shutdown`, a power cut), it leaves the release `pending-upgrade`, `pending-install` or `pending-rollback` and refuses every later change with "another operation is in progress". `./setup` then stops after step 6, names each such release and prints the command that frees it: `helm rollback`, or `helm uninstall` for a release that was never fully installed. It does not run it itself, because a release looks the same while another helm is at work on it.

### Updating an installation

Run `./setup` again from the newer checkout, in the same mode. It builds the images that changed and upgrades the releases in place; volumes and secrets stay. A run that is going on is lost when the sandbox service is replaced: the old service ends its runs, and the new one does nothing until the old one has ended ([sandbox service](sandbox-service.md#sandbox-service)). The old one has to know this too: in the first update from a version before ticket [#52](https://github.com/pmkDev/agent-microbox-platform/issues/52), and when going back to one, the two can overlap for up to 30 seconds. So update while no run is going on.

An installation from before old runs were cleaned up (ticket [#60](https://github.com/pmkDev/agent-microbox-platform/issues/60)) starts to delete the large outputs of runs older than 90 days with its first update; [how to keep them](#how-long-outputs-are-kept).

An installation from before repositories could be handed over (ticket [#52](https://github.com/pmkDev/agent-microbox-platform/issues/52)) gets, in full mode, the directory `/var/lib/amp-handover` on the machine, made with `sudo`, and two volumes with their claims in the cluster (`amp-handover-amp` and `amp-handover-amp-runs`); in lite mode the same came with ticket [#66](https://github.com/pmkDev/agent-microbox-platform/issues/66). `./setup` of an older checkout goes back the same way. After that, wait until `k3s kubectl get pv` no longer shows the two volumes before you update again: one that is still being deleted leaves the new sandbox service `Pending`, and another `./setup` repairs it. An older `./teardown` does not know the directory: use the newer one, or remove it with `sudo rm -r /var/lib/amp-handover`.

An installation from before the image store (ticket [#63](https://github.com/pmkDev/agent-microbox-platform/issues/63)) gets it in full mode: the directory `/var/lib/amp-image-store`, its volume and the download that fills it. Until `./setup` has filled it, runs end as `image_rejected`, and also after an update that raises agent-microbox. An older `./teardown` does not know the directory: use the newer one, or remove it with `sudo rm -r /var/lib/amp-image-store`.

### State on the machine

Everything setup creates outside the cluster and this checkout is under `${XDG_STATE_HOME:-~/.local/state}/amp` (`AMP_STATE_DIR` overrides it): the pinned tools, Helm's own directories, the kubeconfig (mode 0600), the chosen mode, upstream, monitoring choice and how long outputs are kept (`keep-outputs`), the list of images setup built or began to build, the markers that setup installed k3s, the Prometheus operator's CRDs or Ollama or pulled the model, and the logs of the last image builds and of the last `helmfile`, smoke, scenario and alert test runs. The exceptions are Ollama's systemd drop-in, `/etc/systemd/system/ollama.service.d/amp.conf`, the hand-over storage, `/var/lib/amp-handover`, and in full mode the image store, `/var/lib/amp-image-store`. The kubeconfig k3s writes stays root-only. In lite mode also `lite/` in it (wrangler's pid, log, Durable Object state and `worker.env`, the Worker's two tokens, mode 0600) and outside it `workers/sandbox/node_modules` in this checkout, the `INPUT` and `DOCKER-USER` rules tagged `amp-lite` ([lite mode limits](limits.md#lite-mode-limits)), and while `wrangler dev` runs, one sandbox container and one egress sidecar per run (`docker ps --filter name=-amp-sandbox-RunSandbox-`).

### What `./teardown` does

A k3s that was there before setup must answer: AMP cannot be removed from one that is stopped, and comes back when it starts. Then `./teardown` says so and ends with an error before it removes anything, so its state directory stays too. Start k3s (`sudo systemctl start k3s`) and run it again, or uninstall that k3s if nothing else needs it.

0. Lite mode: `wrangler dev` (which removes its containers), any sandbox container it left, an `amp-lite-model` container an older lite mode left, and the `INPUT` and `DOCKER-USER` rules tagged `amp-lite`.
1. If setup installed k3s, `k3s-uninstall.sh`, which removes every release, image and volume with it. If k3s was there before, `helmfile destroy`, the three namespaces (with the secrets setup created), the Prometheus operator's CRDs if setup installed them (Helm never deletes CRDs), and AMP's images in k3s; k3s stays. Either way the data on volumes goes: monitoring's and the sandbox service's run store. So does the hand-over storage, `/var/lib/amp-handover`, with any repository a crash left there; setup's `sudo` made it, so removing it needs `sudo` too. The image store goes the same way.
2. The images setup built with docker. Docker's build cache is docker's own (`docker builder prune`).
3. Ollama: the model if setup pulled it, all of Ollama (unit, binary, libraries, user, models) if setup installed it, else only setup's drop-in, and Ollama restarted with its own configuration.
4. The state directory, and an imported corpus in `local/corpus/`.
5. A check that nothing is left: no state directory, no hand-over storage or image store, no `wrangler dev` of `workers/sandbox`, no sidecar guard, no lite-mode container or firewall rule, no `localhost/amp/*` docker image, no Ollama drop-in (nor Ollama, when setup installed it), and no k3s binary, unit or data (when setup installed it) or no AMP namespace, volume, cluster role or image in the remaining k3s.

Evidence in `docs/evidence/` is part of the repository and stays.

## Charts

One chart per AMP service under [`deploy/charts/`](../deploy/charts/) and one helmfile release each, instead of one umbrella chart. A release is diffed, upgraded and rolled back on its own, `helmfile apply` touches only what changed, and the credential path (the key proxy's chart) stays small enough to review in one sitting. The RAG agent was added this way: one chart, one release, and Postgres with pgvector as a third-party release.

| Release | Chart | What it deploys |
|---|---|---|
| `amp-base` | `amp-base` | Default deny (ingress and egress) and cluster DNS for both namespaces, the `forwarder` service account in `amp-runs`, and run pods' egress to the PII service. |
| `amp-mock-model` | `amp-mock-model` | The mock model, the key proxy's upstream. As a service it echoes messages that start with `Echo: `. |
| `amp-key-proxy` | `amp-key-proxy` | The key proxy, its configuration, and the credential mounted from `amp-model-credential`; with [real Claude](real-claude.md) the token refresher beside it and no Secret, or the Secret with your own API key instead. |
| `amp-pii-redis` | `cloudpirates/redis` 0.42.11 | Redis for the pseudonym mapping and the run logs that are not fetched yet: one instance, nothing written to disk, at most 384 MB, no password. |
| `amp-pii-service` | `amp-pii-service` | The PII service, a cluster role that can only create TokenReviews, and the policy that closes its Redis to everyone else. With monitoring it also has the Langfuse project keys, for the runs' traces. |
| `amp-rag-postgres` | `cloudpirates/postgres` 0.24.1 | Postgres with pgvector (the image CI pins), no persistence: the RAG agent ingests the corpus at every start. |
| `amp-rag-agent` | `amp-rag-agent` | The RAG agent with its own service account (the PII service's `--rag-agent-account`) and a projected token; its DSN is put together in the pod from the dummy password, and the policy that closes Postgres to everyone else. |
| `amp-kvm-device-plugin` | `amp-kvm-device-plugin` | Full mode only, in `kube-system`: generic-device-plugin, `/dev/kvm` as the resource `devic.es/kvm` ([ADR-0011](adr/0011-kvm-device-plugin-runtime-default-profiles.md)). The only privileged pod. |
| `amp-microvm` | `amp-microvm` | Full mode only, in `amp-runs`: the forwarder's configuration and the [image store](microvm-backend.md#the-image-store) ([ADR-0022](adr/0022-image-store.md)). |
| `amp-sandbox-service` | `amp-sandbox-service` | The sandbox service with the fake backend, in full mode the microVM backend (its configuration ConfigMap, its own service account with a Role in `amp-runs`), or in lite mode the container backend (its token and Role only start [package fetches](container-backend.md#packages); state values `sandbox.backend`, `sandbox.workerAddress`, [`values/sandbox-service.yaml.gotmpl`](../deploy/values/sandbox-service.yaml.gotmpl)), and the reviewed agent definitions ([`agents.toml`](../deploy/charts/amp-sandbox-service/agents.toml), with `scripted` for the scenarios), and the run store: a PersistentVolumeClaim (`amp-sandbox-service-runs`, k3s's local-path storage), so stored runs and the drift baselines outlive restarts. |
| `amp-exporter` | `amp-exporter` | The exporter, reading the sandbox service's run store read-only (installed after it). |
| `amp-smoke` | `amp-smoke` | The scenario pods, as Helm tests, and a ConfigMap naming them and their image. |

With monitoring, in namespace `amp-monitoring` (helmfile `condition: monitoring.enabled`):

| Release | Chart | What it deploys |
|---|---|---|
| `amp-monitoring-base` | `amp-monitoring-base` | The namespace's default deny and each component's traffic, and the Grafana dashboard ConfigMap (JSON under [`dashboards/`](../deploy/charts/amp-monitoring-base/dashboards/)). |
| `amp-prometheus-stack` | `prometheus-community/kube-prometheus-stack` 96.2.2 | The Prometheus operator and its CRDs, Prometheus, Alertmanager with the Slack receiver, Grafana. No node exporter, kube-state-metrics, cluster scraping or default rules and dashboards. |
| `amp-langfuse-postgres`, `amp-langfuse-redis`, `amp-langfuse-minio` | `cloudpirates/postgres` 0.24.1, `cloudpirates/redis` 0.42.11, `cloudpirates/minio` 0.14.0 | Langfuse's stores; Postgres and MinIO on volumes, Redis without. |
| `amp-langfuse-clickhouse` | `amp-clickhouse` | Single-node ClickHouse for Langfuse (the official chart deploys ClickHouse only through the ClickHouse operator, which needs cert-manager). |
| `amp-langfuse` | `langfuse/langfuse` 2.4.1 (Langfuse 4.98.0) | Langfuse web and worker, its bundled stores off, initialized headless with the project `amp-local` and its keys. |
| `amp-monitoring` | `amp-monitoring` | ServiceMonitors for the PII service, the exporter and the RAG agent, AMP's alert rules, and `amp alert test` as a Helm test. |

AMP's own images are referenced as `localhost/amp/<name>:<tag>` with `imagePullPolicy: Never`, so the cluster runs exactly what setup imported and never pulls a look-alike. A chart's `image.digest`, when set, references the image by digest instead of tag; the same images built from `main` are published signed to GHCR ([Published images](#published-images)), but setup does not use them. Third-party charts are pinned by version and their images by digest in the chart. Every pod runs as UID 65532 with a read-only root filesystem, no capabilities, no privilege escalation and the runtime's default seccomp profile.

### Network

| Pods | Ingress from | Egress to |
|---|---|---|
| run pods (`amp-runs`, `app.kubernetes.io/component=run`) | nobody | the PII service |
| microVM run pods (also `app.kubernetes.io/name=amp-microvm-run`) | nobody | nothing more: their images come from the [image store](microvm-backend.md#the-image-store) |
| the image store's job (full mode, `app.kubernetes.io/component=image-store`) | nobody | HTTPS (443) to public addresses, to download the box images and toolchains and check their signatures ([ADR-0022](adr/0022-image-store.md)) |
| pods of check boxes (`app.kubernetes.io/component=check`, `app.kubernetes.io/name=amp-microvm-run`) | nobody | nothing ([ADR-0019](adr/0019-checks-in-a-second-sandbox.md)) |
| pods of a package fetch (`app.kubernetes.io/name=amp-package-fetch`) | nobody | HTTPS (443) to public addresses, nothing in the cluster but DNS ([ADR-0020](adr/0020-package-fetch.md)) |
| PII service | run pods, the RAG agent, the sandbox service (for [run logs](adr/0017-run-log-from-the-model-traffic.md)); in lite mode also the Worker from the node's `cni0` address, port 8080 | the key proxy, its Redis, the API server (TokenReview); with monitoring also Langfuse's web server |
| RAG agent | nobody ([callers](../packages/amp-rag-agent/README.md#who-may-call-it) come through a port-forward) | the PII service, its Postgres |
| its Postgres | the RAG agent | nothing |
| its Redis | the PII service | nothing |
| key proxy | the PII service | its upstream: the mock model, or with `--upstream ollama` Ollama on the host's pod-network gateway (e.g. `10.42.0.1`), port 11434 only (values `upstream.egress`) |
| mock model | the key proxy | nothing |
| sandbox service, exporter | nobody ([callers](run-interface.md#reaching-it) come through a port-forward); with monitoring, Prometheus on the exporter's metrics port | the exporter nothing; the sandbox service the PII service, in lite mode also the Worker's address and port on the node, in both modes also the API server |
| PII service and RAG agent metrics ports | with monitoring, Prometheus | |
| RAG agent, with monitoring | | also Langfuse's web server |
| Prometheus (`amp-monitoring`) | Grafana | AMP's metrics targets, each on its metrics port only (pods labelled `amp.pmkdev.github.io/metrics-port=<port>`: the PII service and RAG agent on 9090, the exporter on 9464), Alertmanager, the API server (service discovery) |
| Alertmanager | Prometheus, Grafana, alert test pods | HTTPS (443) to any address outside the cluster and the private ranges: meant for the Slack webhook, but a NetworkPolicy cannot name a host, so any public HTTPS host ([limits](limits.md#monitoring-limits)); and pods labelled `amp.pmkdev.github.io/alert-receiver=true` on port 8080 (values `alertmanager.localReceivers.ports`) |
| Grafana | nobody (a port-forward) | Prometheus, Alertmanager |
| Prometheus operator | nobody | the API server |
| Langfuse web | the RAG agent, the PII service (and a port-forward) | its Postgres, Redis, ClickHouse, MinIO |
| Langfuse worker | nobody | its Postgres, Redis, ClickHouse, MinIO |
| its Postgres, Redis, ClickHouse, MinIO | Langfuse web and worker (MinIO also its bucket-init Job) | nothing |

Every pod also reaches cluster DNS. The API server rule names its real address, because a NetworkPolicy sees the address behind the `kubernetes` Service; setup reads it from the cluster and passes it as a state value. The table is checked twice. In T1, [`packages/amp-charts`](../packages/amp-charts/README.md) renders AMP's releases of the helmfile with the pinned helm, as setup applies them, and decides each connection of the table by Kubernetes's NetworkPolicy rules, with and without monitoring and with Ollama. In T2, [`deploy/check-network-policies.sh`](../deploy/check-network-policies.sh) proves it with probe pods that wear each component's labels. It reads the key proxy's upstream from its deployed configuration: with Ollama, the key proxy must reach Ollama and no longer the mock, and no other pod may reach Ollama.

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

- **Langfuse** (self-hosted, the official chart): Grafana's user is `admin`, Langfuse's `admin@amp.localhost`. The RAG agent sends every question's trace to the project `amp-local` with the keys from `amp/amp-langfuse-keys`; the PII service sends one trace per run there, with the same keys and pseudonymized text only ([ADR-0017](adr/0017-run-log-from-the-model-traffic.md)). Without monitoring neither traces anything.
- **Metrics.** Prometheus scrapes the PII service (detections per entity type, refusals), the exporter (runs, denials, durations, secret violations) and the RAG agent (model-path latency and errors by status, answers and refusals; `amp_rag_model_call_seconds`, `amp_rag_model_call_errors_total`, `amp_rag_answers_total`). The key proxy exposes no metrics yet ([limits](limits.md#monitoring-limits)).
- **Dashboard.** "AMP platform" in Grafana's folder AMP: model-path latency and errors, PII detections per type, sandbox runs and denials, scrape targets. It is code: [`amp-platform.json`](../deploy/charts/amp-monitoring-base/dashboards/amp-platform.json), provisioned read-only.
- **Alert rules** ([`prometheusrule.yaml`](../deploy/charts/amp-monitoring/templates/prometheusrule.yaml)): a service not scraped for 5 minutes, model-path errors, a secret violation, and behavioral drift.
- **Behavioral drift** ([ADR-0007](adr/0007-drift-split-by-data-location.md), [`rules/drift.yaml`](../deploy/charts/amp-monitoring/rules/drift.yaml)). A run names its catalog scenario (`amp run --scenario`, `scenario` in `POST /v1/runs`). The exporter computes, per scenario, the newest run's signals and the mean, standard deviation, minimum and maximum of the up to 50 runs before it (`amp_drift_*`, [exporter README](../packages/amp-exporter/README.md#drift-baselines)); Prometheus counts runs, not days, because its own ranges are time-based. Once a scenario's baseline holds 20 runs:

  | Alert | Fires when the newest run |
  |---|---|
  | `AmpDriftFirstSeenHosts` | tries hosts no earlier run of its scenario tried, more than the baseline's mean + 3 standard deviations (a steady scenario: any new host) |
  | `AmpDriftDeniedHosts` | was denied more or fewer distinct hosts than any baseline run |
  | `AmpDriftRunDuration` | took longer or shorter than the baseline mean by more than 3 standard deviations, half the mean and 5 seconds |
  | `AmpDriftPiiDetectionRate` | sent more or fewer PII values per model request than any baseline run that called the model (the PII service's count; only runs whose model calls go through it, i.e. full mode and local lite mode, have a rate, and this alert waits for 20 of them) |

  Each alert names the scenario and the run id and goes to Slack like every other; it resolves with the scenario's next ordinary run. The rules use instant values only, so a gap of days between runs changes nothing, and a restarted Prometheus loses nothing: the exporter recomputes everything from the stored runs. The PII detection rate exists only in full mode ([limits](limits.md#monitoring-limits)).

### Monitoring's data

Metrics and traces survive a restart of the pods, the cluster or the machine, and a further `./setup`; `./teardown` removes them. Each store has a volume of k3s's local-path storage, a directory under `/var/lib/rancher/k3s/storage/`. It does not enforce the size a claim asks for, so the disk use is bounded by what each store deletes and refuses:

| Store | Volume | What bounds it |
|---|---|---|
| Prometheus | 2 Gi | Metrics older than 7 days, and the oldest beyond 1 GB, are deleted. |
| ClickHouse (traces, scores) | 10 Gi | A TTL of 90 days on every table of Langfuse's database but `schema_migrations`, which includes dataset run items and the audit log (set by `./setup`; a TTL Langfuse sets itself stays). No new rows while less than a tenth of the disk is free; merges and deletes go on. ClickHouse's own `query_log` 7 days, its other logs off. |
| MinIO (raw events, media) | 5 Gi | Objects expire after 90 days; a hard quota of 5 GiB refuses further uploads (both set by `./setup`). |
| Postgres (projects, keys, prompts) | 2 Gi | Grows with what is configured, not with traffic. |
| Grafana (users, sessions, annotations) | 1 Gi | Grows with what is configured, not with traffic. |

`AMP_TRACE_RETENTION_DAYS=30 ./setup` changes the 90 days of ClickHouse and MinIO; set it on every run. A store that refuses writes loses traces, not runs.

The first `./setup` over an installation from before these volumes creates them empty: what the pods held is gone, and setup restarts Langfuse so that it sets up the new stores.

The volumes open only with the credentials they were written with, in Secrets that `./setup` never overwrites; with a Secret gone and its volume still there, it stops. What this does not bound is in the [limits](limits.md#monitoring-limits).

### How long outputs are kept

The sandbox service deletes a run's patch, its log and what its checks printed 90 days after the run was accepted. That is final; [what stays of a run](sandbox-service.md#what-stays-of-a-run) is its summary, check results, factory state and events. This holds with and without monitoring.

```sh
./setup --keep-outputs 30        # days, 1 to 36500
./setup --keep-outputs forever   # switched off: nothing is deleted
```

`./setup` remembers the choice, so a later run without the option keeps it. It stops when it cannot store the choice, or finds it empty or unreadable: name it again then. It remembers it in its [state directory](#state-on-the-machine), so another user's `./setup`, or one after that directory was deleted, does not know it: when the installed release then has another time than 90 days, `./setup` stops before it changes anything and names the option that keeps it (when k3s does not answer at first, as soon as it does and before AMP is changed). `./teardown` forgets it, together with all runs. A shorter time takes effect as soon as `./setup` has restarted the service: older runs lose their large outputs then. **When you [update](#updating-an-installation) an AMP from before this existed,** the first `./setup` sets 90 days, says so, and the service deletes the large outputs of the runs that are older by then. To keep them, pass `--keep-outputs forever` to that `./setup`. Without `./setup`, the setting is the value `runStore.keepOutputsDays` of the chart `amp-sandbox-service` (0: for ever).

### Alerts to Slack

Alertmanager's native Slack receiver posts every alert to one incoming webhook, read from the Secret `amp-monitoring/amp-slack-webhook` (key `url`) each time it sends. The kubelet refreshes the mounted Secret only after its sync period, so when `./setup` replaces the URL it restarts Alertmanager before the alert test. `./setup` writes it from `AMP_SLACK_WEBHOOK_URL`, or asks for it once when run interactively; without one it writes a placeholder (`http://127.0.0.1:9/…`), so alerts stay in Alertmanager and nothing leaves the machine. The URL is never in the repository, a Helm value or a release record. To set or change it later: `AMP_SLACK_WEBHOOK_URL=<url> ./setup`, which also reruns the alert test.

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

## A job-radar corpus

`./setup --corpus job-radar=<path>` lets the RAG agent answer from real postings (spec user story 12). Make the snapshot with [job-radar](https://github.com/pmkDev/job-radar)'s CLI (`npm run snapshot` there writes `.job-radar/snapshot.json`), then pass its path. Setup runs `amp-corpus-import-job-radar` ([`packages/amp-corpus`](../packages/amp-corpus/README.md#a-job-radar-snapshot)) in the RAG agent's image with no network, the snapshot on stdin; the postings come out gzip-compressed into `local/corpus/job-radar.jsonl.gz`, which git ignores. That file goes into the ConfigMap `amp/amp-rag-corpus` (created or replaced with kubectl, never through Helm, so no posting is in a Helm value or release record), the RAG agent mounts it, and at start it ingests the postings into their own pgvector table (`rag_posting_vectors_job_radar`), so the two corpora never mix. The ConfigMap's SHA-256 is a pod annotation: a new import restarts the agent. Setup prints counts only, never a posting.

Without `--corpus`, the invented corpus is used: the ConfigMap goes, the agent restarts on the corpus in its image, and `local/corpus/` stays until `./teardown`. A compressed import over 760,000 bytes does not fit a ConfigMap (1 MiB, base64-encoded); setup stops and asks for a smaller snapshot. The imported postings carry no PII labels and never take part in an eval; real-data results are not public evidence.

## Real Claude

`./setup` never switches to real Claude. On a deployed platform `deploy/upstream.sh claude` does, without a stored key, or `deploy/upstream.sh claude-key`, with your own API key, and `deploy/upstream.sh mock` switches back: [Real Claude on the local cluster](real-claude.md). While it is on, `./setup` stops before it does anything, because it would switch real Claude off without a word; it stops too when the cluster cannot say which upstream it has. `local/claude.env` holds the IDs of the setup at Anthropic (no secret); `./teardown` leaves it, so that a new cluster only needs its keys registered.

## The Ollama option

`./setup --upstream ollama` makes Ollama on this machine the key proxy's upstream, so coding agents and the RAG agent run against a real open-weights model, with no key anywhere (spec, user story 11). It needs an NVIDIA GPU that `nvidia-smi` sees (on WSL2, through the Windows driver). Without `--upstream`, setup asks when it finds a GPU and defaults to the mock model; the choice is kept for later runs.

What setup does for it (step 6b), each part idempotent:

1. **Ollama.** One that is installed is used, if it is at least 0.14.0, the first with the Anthropic Messages API, and runs as the systemd unit `ollama`, as Ollama's installer sets it up. A missing one is installed from the release pinned in [`deploy/pins.env`](../deploy/pins.env) (`OLLAMA_VERSION`, with its SHA-256; unpacking it needs `zstd`), and teardown uninstalls it.
2. **Its configuration**, as the drop-in `/etc/systemd/system/ollama.service.d/amp.conf`, which teardown removes:
   - `OLLAMA_HOST=<gateway>:11434`, where the gateway is the host's address on k3s's pod-network bridge `cni0` (usually `10.42.0.1`). Ollama runs on the host, outside k3s, and listens on loopback by default, which pods cannot reach. On the bridge pods reach it without leaving the pod network, and the LAN-facing interfaces do not carry the address. Setup reads it from `cni0` (`ip -4 addr show cni0`) and checks it lies in the node's pod CIDR. `cni0` exists only once k3s runs a pod, so this step comes after the node is Ready and waits up to 3 minutes for the bridge; a k3s without flannel has none, and then setup stops: there is no fallback to a wider address. On WSL2 k3s runs inside the WSL VM, so `cni0` is local there too. Ollama then no longer answers on loopback: use `export OLLAMA_HOST=<gateway>:11434` for your own `ollama` commands. Setup checks that Ollama does not answer at the node address. Ollama has no authentication: see [limits](limits.md#ollama-limits).
   - `After=k3s.service`, `Restart=always`, `RestartSec=5`, `StartLimitIntervalSec=0`: at boot the bridge address appears only with k3s's pod network, so Ollama fails to bind until then and retries without giving up.
   - `OLLAMA_CONTEXT_LENGTH=65536`. Ollama's default for a 16 GB card is 4096 tokens, and it cuts longer prompts off without an error; Claude Code's system prompt and tools alone are about 20k tokens, and Ollama recommends at least 64k for it. 64k is what fits on 16 GB next to the model.
   - `OLLAMA_NUM_PARALLEL=1`: every parallel request gets a context cache of its own, and there is room for one.
3. **Reachable on the bridge and only there**: it answers at `http://<gateway>:11434`, where the key proxy calls it, and not at the node's InternalIP.
4. **The model**, `gpt-oss:20b` (`OLLAMA_MODEL`), pulled if missing (about 14 GB); teardown removes it only if setup pulled it. Its manifest digest is pinned in `OLLAMA_MODEL_DIGEST`; while that is empty, setup prints the digest it found so it can be pinned.
5. **The platform** with `upstream.name: ollama` (a state values file): the key proxy calls `http://<gateway>:11434` with no credential (no Secret is mounted) and `count_tokens = false`, its NetworkPolicy allows exactly `<gateway>/32` port 11434, and the RAG agent asks for `gpt-oss:20b`. The mock model still runs, unreachable. In lite mode the sandboxes' model calls reach Ollama the same way, through the PII service and the key proxy ([ADR-0014](adr/0014-lite-mode-worker-calls-the-pii-service.md)); with a real agent the model name the agent sends must be one Ollama serves.
6. **The smoke test** becomes one model call through the deployed chain, as a run's forwarder makes it: a forwarder token from `kubectl create token` (TokenReview), the PII service through a port-forward, the key proxy, Ollama. The answer is in `ollama-smoke.json` in the state directory.

The gateway is the first address of the node's pod CIDR, which k3s keeps across restarts, so a changing node address (WSL2 after `wsl --shutdown`) does not affect it. This narrows the spec, which says the key proxy reaches Ollama "at the node address": the node address is the LAN-facing one, and an unauthenticated model server must not listen there.

### Why gpt-oss:20b

On the reference machine's 16 GB GPU, the model has to fit with a 64k context, and Claude Code depends on tool calling that holds up over many turns.

- **gpt-oss:20b** (OpenAI, Apache 2.0): a mixture of experts with 3.6B of 21B parameters active, trained with its expert weights in MXFP4, so Ollama's 13 GB is the model as released, not a lossy quantization. Half its layers attend to a window of 128 tokens, so a 64k cache needs about 1.5 GB: model and cache stay on the GPU. Tool calling and reasoning are trained in, and it has a 128k context.
- `qwen3-coder:30b` and `glm-4.7-flash` are strong agentic coders, but at 4 bits about 19 GB: part of them runs on the CPU on a 16 GB card.
- `devstral-small-2` (24B) fits at 4 bits (about 15 GB), but leaves no room for a 64k cache.

A 24 GB card fits the larger ones: change `OLLAMA_MODEL` (and clear `OLLAMA_MODEL_DIGEST`) and rerun `./setup`.

### The reference-machine test

The conformance suite's non-streaming and streaming cases (plain, multi-turn, system prompt, tool round trip, streamed text, streamed tool use) through forwarder -> PII service -> key proxy -> Ollama, each compared with the same request sent to Ollama directly. The forwarder is its real binary on the host, with a real forwarder token; PII service and key proxy are the deployed ones, so the key proxy's NetworkPolicy is on the path. A real model words its answers differently every time, and through the PII service it reads pseudonyms, so the comparison is by shape: status, streaming, stop reason, the tools called with complete input, a text answer, counted output tokens. It also proves that `count_tokens` is refused before Ollama.

GitHub's runners have no GPU, so it runs only on the reference machine, after `./setup --upstream ollama`:

```sh
uv run --locked pytest -m reference_machine crates/forwarder/tests/conformance/test_ollama_reference.py
```

A plain `pytest` run leaves it out (marker `reference_machine`). Invoked as above, it fails, never skips, when the platform or Ollama is not there. `KUBECTL` and `KUBECONFIG` override `k3s kubectl` and setup's kubeconfig. Without a GPU, `test_ollama_chain.py` runs the same suite in T1 against a fake Ollama with Ollama's quirks.

## Published images

Spec: [Supply chain](spec/amp.md#supply-chain), user story 83. [`.github/workflows/images.yml`](../.github/workflows/images.yml) builds every image AMP builds, on every pull request and every push to `main`, and is the only workflow that scans them, with Grype ([`scan-images.sh`](../.github/t2/scan-images.sh): a HIGH or CRITICAL vulnerability with a fix fails it, unless [`image-scan-ignore.json`](../.github/image-scan-ignore.json) ignores it with a reason). Its job `images` is the required check: it passes only when every image was built and scanned. On a push to `main` of this repository, and only then, once every image has passed the scan:

1. `publish` pushes each scanned image (checked by its image ID) to `ghcr.io/pmkdev/amp-<name>`, tagged `sha-<commit>` and `main`, and from then on references it by the digest the registry reports;
2. attaches SLSA build provenance and an SPDX SBOM (Syft, from the scanned image) as attestations ([`actions/attest`](https://github.com/actions/attest)), pushed to the registry next to the image;
3. signs it keyless with cosign through GitHub Actions OIDC;
4. `verify`, a job with read access only, checks every image's signature against exactly this workflow on `main` and both attestations against the same workflow and ref, and records the digests in the run's summary and its artefact `image-digests`.

Pull requests (from forks too) build and scan only: no push, no signature, no OIDC token. Pushes to other branches and tags start nothing. The images are built in a job with read access only; `publish` is the only job that can write packages or mint an OIDC token, and it builds nothing. T1 ([`test_images_workflow.py`](../packages/amp-charts/tests/test_images_workflow.py)) proves these conditions and permissions on the workflow file, that the scan comes before the push, that every Dockerfile in the repository is published under one name, and runs the steps with stand-in tools.

The registry, Sigstore and a download can fail for a moment (`docker push` ending in `unknown blob`, GitHub refusing a release download). The downloads of Grype and cosign, the registry login, the pushes, the read of the pushed digest, `cosign sign`, `cosign verify` and `gh attestation verify` are each tried up to four times, after pauses of 15, 45 and 120 seconds; no pause starts that would end more than six minutes into its step, and the job's timeout bounds the rest. A wrong checksum, image ID or digest is checked outside the retries and fails at once. A refused signature or attestation looks like a registry outage, so it is asked again and fails the run after the last try. The attest steps are not wrapped: `actions/attest` retries its own requests to the registry up to three times, but only on a network error or a 408, 429 or 5xx answer; any other refusal, an `unknown blob` sent with another 4xx status among them, fails the job at once. cosign is the release binary pinned in the workflow by version and SHA-256 (`COSIGN_VERSION`, `COSIGN_SHA256`); a bump changes both, and the pair in the T1 test, by hand.

| Image | Built from | Used by |
|---|---|---|
| `ghcr.io/pmkdev/amp-key-proxy` | `crates/key-proxy/Dockerfile` | the key proxy |
| `ghcr.io/pmkdev/amp-token-refresher` | `crates/token-refresher/Dockerfile` | the key proxy's pod, with [real Claude](real-claude.md) |
| `ghcr.io/pmkdev/amp-forwarder` | `crates/forwarder/Dockerfile` | full mode's run pods |
| `ghcr.io/pmkdev/amp-mock-model` | `packages/amp-mock-model/Dockerfile` | the mock model |
| `ghcr.io/pmkdev/amp-pii-service` | `packages/amp-pii-service/Dockerfile` | the PII service (and the live demo's) |
| `ghcr.io/pmkdev/amp-sandbox-service` | `packages/amp-sandbox-service/Dockerfile` | the sandbox service |
| `ghcr.io/pmkdev/amp-exporter` | `packages/amp-exporter/Dockerfile` | the exporter |
| `ghcr.io/pmkdev/amp-rag-agent` | `packages/amp-rag-agent/Dockerfile` | the RAG agent |
| `ghcr.io/pmkdev/amp-cli` | `packages/amp-cli/Dockerfile` | the scenario and alert test pods, `amp` from setup |
| `ghcr.io/pmkdev/amp-microvm-runner` | `packages/amp-sandbox/Dockerfile.microvm-runner` | full mode's run pods |
| `ghcr.io/pmkdev/amp-sandbox-image` | `workers/sandbox/container/Dockerfile` | the live demo's sandboxes, and lite mode's without [Claude Code](container-backend.md#claude-code) (both built by wrangler) |

`./setup` keeps building these from the checkout (step 7): what runs is exactly the checkout, local changes included, and nothing is pulled from a registry for it. The published images make what `main` built traceable to this repository: verify one with [cosign](https://docs.sigstore.dev/cosign/system_config/installation/) and, for the attestations, the GitHub CLI:

```sh
image=ghcr.io/pmkdev/amp-key-proxy
digest=$(docker buildx imagetools inspect "$image:main" --format '{{.Manifest.Digest}}')   # or a digest from image-digests
cosign verify "$image@$digest" \
  --certificate-identity https://github.com/pmkDev/agent-microbox-platform/.github/workflows/images.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
gh attestation verify "oci://$image@$digest" --repo pmkDev/agent-microbox-platform \
  --signer-workflow pmkDev/agent-microbox-platform/.github/workflows/images.yml --source-ref refs/heads/main
gh attestation verify "oci://$image@$digest" --repo pmkDev/agent-microbox-platform \
  --signer-workflow pmkDev/agent-microbox-platform/.github/workflows/images.yml --source-ref refs/heads/main \
  --predicate-type https://spdx.dev/Document/v2.3
```

`sha-<commit>` names the image of one commit of `main`; `main` moves with every publish. Verify by digest, never by a tag alone.

## T2 in CI

[`.github/workflows/t2-setup.yml`](../.github/workflows/t2-setup.yml) runs on a GitHub-hosted runner (4 vCPUs, 16 GB): `./setup --non-interactive --mode lite --allow-undersized` (k3s, image builds and imports, the container backend's Worker behind its host firewall, the platform with the full monitoring stack, the smoke test, the alert test against the placeholder), uploads the evidence, starts a webhook stub in Slack's place ([`alert-webhook-stub.yaml`](../.github/t2/alert-webhook-stub.yaml)) and runs `./setup` with `AMP_SLACK_WEBHOOK_URL` pointing at it, which must deliver the test alert to the stub; provokes a behavioral drift ([`check-drift.sh`](../.github/t2/check-drift.sh): 20 runs of scenario `forbidden-host` through the sandbox service, each denied the same host, then one that also tries a new host), whose `AmpDriftFirstSeenHosts` for that run must reach the stub; asks the RAG agent one question with invented personal data and checks ([`check-monitoring.sh`](../.github/t2/check-monitoring.sh)) that Langfuse holds its trace with pseudonyms in place of that data, that Prometheus scrapes the three services and saw the model call, and that Grafana serves the dashboard, then ([`check-persistence.sh`](../.github/t2/check-persistence.sh)) deletes every monitoring pod and finds the earlier metric, trace and each store's data again, also after a further `./setup` that changes nothing, and has ClickHouse and MinIO refuse a write at their limits; runs `./setup` again and fails on any `[done]`, proves the NetworkPolicies (monitoring's too), proves lite mode's model path ([`check-lite-model-path.sh`](../.github/t2/check-lite-model-path.sh): a sandbox's model call with an invented name, which the model receives as a pseudonym, in the PII service's and the key proxy's logs; and no direct path from a sandbox to the PII service, the key proxy, the mock model, the API server, the kubelet or the Worker's API, which all answer this machine), proves that `amp kill` refuses every model call, a lite sandbox's too, and that `amp kill --release` resumes them ([`check-kill-switch.sh`](../.github/t2/check-kill-switch.sh)), proves that the no-real-key check catches a planted non-dummy value and a planted key-shaped value, runs `./teardown` twice and checks that nothing is left on the runner. On `main`, and on a pull request that touches a monitoring or evidence file other than text and images ([`changes.py`](../.github/t2/changes.py)), it renders the platform's evidence right after the provoked drift, while its alert fires ([evidence](evidence/README.md)): `amp evidence render setup monitoring` records this job's first `./setup` log with VHS and takes Playwright shots of Alertmanager with the drift alert, Grafana's dashboard, and one question with invented personal data to the RAG agent with its trace in Langfuse (checked through Langfuse's API to hold pseudonyms only); the artefact is `platform-evidence`.

[`.github/workflows/t2-microvm-backend.yml`](../.github/workflows/t2-microvm-backend.yml) runs full mode on a GitHub-hosted runner with KVM: `./setup --mode full --no-monitoring` (scenarios (a), (b) and (d) through the microVM backend in its smoke test), the microVM backend's T2 module (the contract suite, the run pod's tests, the scenarios with the exporter's metrics), the NetworkPolicies, a second `./setup` without `[done]` and `./teardown` ([microVM backend](microvm-backend.md#what-the-tests-prove)). It runs in three parts at once, each on a runner with a `./setup` of its own: AMP's own repository with its checks; the contract suite, the repository config, the run pod and the scenarios, then the NetworkPolicies; and every other test, then the second `./setup` and `./teardown`. Each part checks that its runs left no Job, pod or handed-over repository behind. It fails, never skips, without `/dev/kvm`.

On a pull request into `main` that changes only text and images (listed in [AGENTS.md](../AGENTS.md)) both workflows skip their platform run ([`changes.py`](../.github/t2/changes.py)). The required checks `setup-teardown` and `microvm-backend` are jobs of their own that judge the run: they pass for a good run or for that one reason to skip it, and fail for everything else. On `main` the platform always runs.

[`.github/workflows/t2-container-backend.yml`](../.github/workflows/t2-container-backend.yml) runs the container backend's own T2 on a GitHub-hosted runner: the Worker's type check and tests, then the `SandboxBackend` contract suite and the egress test under `wrangler dev` ([container backend](container-backend.md#what-the-tests-prove)).

## Limits

- `./setup` builds AMP's images on the machine, so docker is needed in both modes. The [published images](#published-images) are not used by setup or the helmfile.
- Lite mode's sandboxes run in this machine's Docker; under `wrangler dev` a host firewall and the sidecar guard limit what they reach: see [lite mode limits](limits.md#lite-mode-limits).
- The sandbox service image installs `git` from Debian's archive at build time (the backends check out workspaces with it).
- Pins with a SHA-256 (`deploy/pins.env`, the k3s install script) need the new SHA-256 by hand when Renovate raises the version.
- New pods are unfiltered for a few seconds, and the key proxy can reach cluster DNS: see [limits](limits.md#network-limits).
- The machine minimums are the spec's proposals until block 1 measures them.
- The Ollama upstream is proven only on the reference machine, not in CI; its limits are in [limits](limits.md#ollama-limits).
- Monitoring's data is bounded mostly by age, and the key proxy has no metrics: see [limits](limits.md#monitoring-limits).
