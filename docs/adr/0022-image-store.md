# ADR-0022: Runs take their box image and toolchains from a store that ./setup fills

- Status: proposed (ticket [#63](https://github.com/pmkDev/agent-microbox-platform/issues/63)); replaces [ADR-0012](0012-microvm-run-pods-fetch-their-image.md).
- Date: 2027-01-02
- Spec: [repository runs](../spec/repository-runs.md), user stories 24 and 25

## Context

Every run downloaded its box image and its toolchains again, checked them with cosign and for that needed HTTPS to any public address (ADR-0012, an interim). agent-microbox can now keep both in an image store: `microbox fetch --store` fills it, `microbox run --store` runs from it without network and checks the signature and every byte again on each use ([its ADR-0015](https://github.com/pmkDev/agent-microbox/blob/main/docs/adr/0015-image-store.md)).

## Decision

- **`./setup` fills the store** with every box image of the agent definitions and every toolchain a repository config can name. It starts one Job from the suspended CronJob `amp-runs/amp-image-store` and waits for it. The Job deletes what no run can use any more, so the store holds no more than the chart names.
- **One pod writes the store and reaches a registry.** It runs only AMP's and agent-microbox's code, gets no credential and no repository, and its NetworkPolicy allows HTTPS to public addresses only.
- **Run pods mount the store read-only and run `microbox run --store`.** They, and the pods of the check boxes, reach no public address any more.
- **No box sees the store.** microbox copies what it checked into the box.
- **The store is not trusted.** An entry that was changed ends the run as `image_rejected` or `toolchain_rejected`; no run falls back to the network.
- The store is a directory of the node (`/var/lib/amp-image-store`), as the hand-over storage is: it survives the cluster's restarts.

## Rejected

- **Filling it before each run, in a pod of its own, with what that run names.** Only what is used is downloaded, but every run waits for one more pod.
- **An init container of the run pod that fills it.** The run pod would keep its public egress and could write the store.
- **Sharing microsandbox's image cache.** It holds unpacked file systems, which nothing can compare with the pinned digest.

## Consequences

- The first `./setup` downloads about 950 MB, toolchains nobody may use included; a later one only what changed.
- A run no longer waits for a registry or Sigstore, and a broken download cannot end it.
- The toolchains the chart names must be those of the microbox release in the runner image: a pin bump changes both. A version the chart misses ends a run as `toolchain_rejected`.
- Sigstore's keys are those compiled into microbox: a key that Sigstore withdraws stays trusted until a newer release is pinned. The pinned digest still decides what boots.
- Every run reads and unpacks the whole image, as agent-microbox's [limits](https://github.com/pmkDev/agent-microbox/blob/main/docs/limits.md) say.
- Lite mode is unchanged: its toolchains are in its image (ADR-0021).
