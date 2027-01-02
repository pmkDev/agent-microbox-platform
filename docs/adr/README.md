# Decision records

One file per decision, `NNNN-short-title.md`, with status, date, context, decision and consequences. Each links the spec section it comes from. Decisions that touch the box build on [agent-microbox's ADRs](https://github.com/pmkDev/agent-microbox/tree/main/docs/adr), which AMP never overrides.

| ADR | Decision |
|---|---|
| [0001](0001-separate-repository-pinned-microbox.md) | Separate repository, agent-microbox as a pinned release |
| [0002](0002-model-path-forwarder-pii-service-key-proxy.md) | The model path: forwarder, PII service, key proxy |
| [0003](0003-two-sandbox-backends.md) | Two sandbox backends; lite mode isolates less |
| [0004](0004-kvm-pod-non-agent-uid.md) | A pod with /dev/kvm, microbox under a non-agent UID |
| [0005](0005-rust-for-credential-path-components.md) | Rust for credential-path components |
| [0006](0006-no-real-credential-on-developer-machine.md) | No real credential on the developer machine; amended: real Claude on request, with short-lived tokens in memory only, or with one's own API key in one Secret; amended: the evidence of one run may come from the maintainer's machine |
| [0007](0007-drift-split-by-data-location.md) | Drift split by data location, with a run-count baseline |
| [0008](0008-invented-corpus-as-public-default.md) | The invented corpus as the public default |
| [0009](0009-typescript-for-the-container-backend-worker.md) | TypeScript for the container backend's Worker |
| [0010](0010-live-demo-deploy-credential.md) | The live demo's deploy credential: a scoped, expiring Cloudflare token in a protected environment |
| [0011](0011-kvm-device-plugin-runtime-default-profiles.md) | /dev/kvm through a device plugin; run pods under restricted Pod Security and the runtime's default profiles; amended: one claim for the hand-over storage, in which the package fetch writes |
| [0012](0012-microvm-run-pods-fetch-their-image.md) | microVM run pods reach public HTTPS for microbox's image fetch and signature check (replaced by 0022) |
| [0013](0013-ci-evidence-federates-in-its-own-environment.md) | The CI evidence run federates in its own environment, with its own rule |
| [0014](0014-lite-mode-worker-calls-the-pii-service.md) | In local lite mode the Worker calls the PII service as a forwarder |
| [0015](0015-versioned-run-interface.md) | One versioned run interface; the factory depends on AMP, never the other way round |
| [0016](0016-seal-each-sandbox-inside-its-sidecars-namespace.md) | In local lite mode each sandbox is sealed inside its egress sidecar's network namespace |
| [0017](0017-run-log-from-the-model-traffic.md) | The run log is made from the model traffic: the PII service records, the sandbox service fetches and stores; amended: process starts take the same way |
| [0018](0018-repository-config.md) | A repository names its toolchains in `.amp.toml`, read from the start commit; `devcontainer.json` is not read; amended: no hooks, hosts, profiles or secrets in its `.microbox.toml` |
| [0019](0019-checks-in-a-second-sandbox.md) | A repository's checks run in a second sandbox, from the start commit's commands, and report through their patch |
| [0020](0020-package-fetch.md) | Locked packages are downloaded by AMP's own code in a pod of its own, and installed in the box; amended: packages are kept for later runs |
| [0021](0021-lite-modes-toolchains-are-in-its-image.md) | Lite mode has every toolchain in its image, signatures checked at setup, and its sidecar guard sets the limits |
| [0022](0022-image-store.md) | Runs take their box image and toolchains from a store that ./setup fills; run pods reach no public address |
