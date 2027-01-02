# ADR-0021: Lite mode has every toolchain in its image, and its sidecar guard sets the limits

- Status: accepted for the toolchains (maintainer decision, 2026-12-28: built in once at setup, not fetched by every run); how the limits are set was decided with ticket [#206](https://github.com/pmkDev/agent-microbox-platform/issues/206)
- Date: 2026-12-28
- Spec: [Repository runs](../spec/repository-runs.md), user story 57; builds on [ADR-0016](0016-seal-each-sandbox-inside-its-sidecars-namespace.md), [ADR-0018](0018-repository-config.md) and [ADR-0019](0019-checks-in-a-second-sandbox.md)

## Context

A repository names its toolchains and limits in `.amp.toml`. In full mode agent-microbox fetches the named toolchains for every run, checks each bundle's signature and gives the box its size. Lite mode has no agent-microbox. It has `wrangler dev`, whose workerd starts one Docker container per run from an image that is built beforehand.

workerd's container API has a size for a container (`instance`) and labels. With the pinned `wrangler dev` 4.177.0 neither reaches Docker: the container has no memory or CPU limit, whatever the Worker asks for. A container's environment variables do reach it.

## Decision

- **The toolchains are built into lite mode's own image,** all of them, from the same bundles that full mode uses, by the digests of the agent-microbox release that full mode has. A test fails when the two releases differ.
- **`./setup` checks the bundles' signatures before the image is built,** with a pinned `cosign` and the identity of agent-microbox's image workflow, and stops when one cannot be verified. It checks again when a digest, `cosign` or the expected signer changes. Docker builds from the same digests, so what was checked is what is built in.
- **A run gets only the toolchains it names.** Each version lies in a directory that only root can enter. The root-only helper that prepares the workspace opens the named ones, and refuses a name or version that the image does not have.
- **The sidecar guard sets the limits.** The Worker gives the container its size as two variables; `deploy/lite-sidecar-guard.sh`, which already follows Docker's events, sets them with `docker update`. The helper waits until the container's own cgroup shows the memory limit and fails the start after 30 seconds, as it does for the sidecar's rules. So no agent runs in a container without the size its repository asked for.
- **What Docker does not enforce is on the record as not enforced:** the disk, and CPUs beyond what the machine has, in the run's events (`"enforced": false`).
- **A check box is a second container** with the same toolchains and size, without the handler for the model host.

Rejected:

- **Fetching the bundles for every run,** as full mode does. Each run would load up to 312 MB, and AMP would have to rebuild agent-microbox's check of them and pass large files through the Worker. The digests protect the content in both cases.
- **Toolchains in the published image.** The live demo uses it, and its fixed tasks need none.
- **`docker run` with our own options.** workerd starts the containers; there is no place to put them.

## Consequences

- The image on the user's machine is about 1.3 GB larger, and every start commit pays nothing for it. (The figure is from before agent-microbox v0.4.0. Its second Rust version, 1.100.1, adds about 700 MiB on disk, 256 MB of download.)
- The signature is checked at setup, not per run. A toolchain that is withdrawn later stays until the next `./setup` with a new digest.
- AMP's image scan does not see the toolchains in this image, because it is never published. They are the bundles that agent-microbox scans before it releases them.
- The guard has one more duty and no new privilege: it already has the user's Docker access.
- When a new `wrangler dev` passes `instance` on, the guard's part can go.
