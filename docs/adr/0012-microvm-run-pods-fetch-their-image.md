# ADR-0012: microVM run pods reach public HTTPS for microbox's image fetch and signature check

- Status: accepted (maintainer decision, 2026-12-20; an interim until microbox can verify the agent image offline, tracked in [agent-microbox#35](https://github.com/pmkDev/agent-microbox/issues/35))
- Date: 2026-12-20
- Replaced by [ADR-0022](0022-image-store.md) (2027-01-02): run pods take images from a local store and reach no public address.
- Spec: [Components](../spec/amp.md#components) (forwarder: "Its NetworkPolicy allows egress only to the PII service"), [Supply chain](../spec/amp.md#supply-chain); ticket #18

## Context

The spec gives the forwarder, and with it the run pod, egress to the PII service only. But in a microVM run pod the `microbox` container is a host in agent-microbox's sense, and on every run it

- checks the agent image's signature with `cosign verify` (INV-02): cosign reads the signature from the image's registry (`ghcr.io`) and Sigstore's trust root (TUF, `tuf-repo-cdn.sigstore.dev`), and
- has the runtime `msb` pull the image by digest (`ghcr.io`, blobs from GitHub's package storage).

Both leave as ordinary HTTPS from the pod. A NetworkPolicy cannot name a host, and microbox runs cosign with a fixed environment (no proxy variables, its configuration.md), so neither can be pointed at an in-cluster mirror without changing how agent-microbox verifies images. The box itself never uses this path: its egress is microbox's policy, enforced by the runtime in user space (amp-forwarder: the host service on the pod's loopback, every name denied, INV-10, INV-14), before any packet reaches the pod's network.

Options:

1. Public HTTPS (TCP 443 to every address but private, link-local and CGNAT ranges) for microVM run pods only, as Alertmanager already has for its Slack webhook. Implemented.
2. Pre-pull and pre-verify images in a separate fetcher pod into a shared cache, and give run pods no internet at all. Needs a shared, writable microsandbox image cache across pods (microbox gives each box its own runtime home; sharing the rest across concurrent pods is unverified) and still needs the signature check inside microbox, which always contacts the registry: so either a change in agent-microbox (an offline verification mode) or a registry mirror the run pods trust as `ghcr.io`.
3. A pinned list of GitHub's and Sigstore's address ranges instead of "public". They change without notice; a stale list fails runs, a wide one gains little.

## Decision

- Option 1: NetworkPolicy `microvm-run-image-fetch` (`deploy/charts/amp-microvm`) lets pods labelled `app.kubernetes.io/name: amp-microvm-run` open TCP 443 to public IPv4 addresses. Plain HTTP, private, link-local and CGNAT addresses and everything in the cluster stay denied; the PII service stays reachable through amp-base's `runs-to-pii-service`. T1 (`test_microvm_charts.py`) and T2 (`deploy/check-network-policies.sh`, probe `probe-microvm-run-pod`) prove exactly that table.
- Option 2 is the follow-up if the maintainer wants run pods without any internet; it starts with an issue in agent-microbox for offline signature verification.

## Consequences

- The NetworkPolicy is no longer a second wall against a box that escaped microbox's egress policy towards public HTTPS hosts; it still is towards the cluster, the node, private networks and every port but 443. The first wall, the runtime's policy, is what agent-microbox's L2 contract test pins.
- Each run downloads its agent image again (no cache across run pods, [limits](../limits.md#microvm-backend-limits)): a run's setup takes the pull's time and the runner's bandwidth.
- The spec's sentence on the forwarder's NetworkPolicy holds for every run pod but the microVM one; this ADR is the exception the spec points to once accepted.
