# ADR-0003: Two sandbox backends; lite mode isolates less

- Status: accepted (owner decision, Philipp)
- Date: 2026-12-19
- Spec: [Modes, platforms and machine](../spec/amp.md#modes-platforms-and-machine), [Components](../spec/amp.md#components), [Live demo](../spec/amp.md#live-demo-lite-mode-on-cloudflare)

## Context

A stranger must be able to follow the README on a machine without KVM, and the public live demo runs on Cloudflare, which offers containers, not microVMs. agent-microbox's ADR-0007 ("No KVM, no box") forbids a weaker fallback inside microbox, because a fallback that can be enabled will eventually be enabled. Offering only full mode would exclude both cases.

## Decision

- The sandbox service depends only on `SandboxBackend` (start, exec, collect, destroy). Full mode and lite mode run the same k3s platform and differ only in the sandbox backend.
- **microVM backend** (full mode): agent-microbox in a Kubernetes Job with the forwarder.
- **container backend** (lite mode): a Worker using Cloudflare Sandbox SDK 1.0 with `enableInternet: false`, one outbound handler per allowed host, and the Cloudflare CA trusted in the container image. The model handler plays the key proxy's role and injects the credential from a Cloudflare secret. Its handlers log denial events in the schema the exporter reads. Locally it runs under `wrangler dev`; the live demo runs the same Worker code.
- Lite mode is never a silent fallback: `./setup` offers it, with the reason, when KVM is missing. The README, the setup output and the demo page say that containers isolate less than microVMs.

## Consequences

- This does not contradict agent-microbox's ADR-0007: microbox still refuses to run without KVM, and lite mode does not use microbox.
- One contract suite runs against the microVM backend, the container backend under `wrangler dev` and a fake backend. The forbidden-host case also runs against the deployed Worker, so a regression like cloudflare/sandbox-sdk#844 cannot go unnoticed.
- Lite mode's isolation claims are weaker and are stated as such, never as equal to full mode.
- Docker becomes a prerequisite for lite mode only.
