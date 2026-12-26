# ADR-0009: TypeScript for the container backend's Worker

- Status: accepted (maintainer decision, 2026-12-20; the implementation in #21 already follows it)
- Date: 2026-12-19
- Spec: [Components](../spec/amp.md#components), [Languages and toolchains](../spec/amp.md#languages-and-toolchains), [Live demo](../spec/amp.md#live-demo-lite-mode-on-cloudflare); ADR-0003, ADR-0005

## Context

AGENTS.md says new services are written in Python, and ADR-0005 puts credential-path components in Rust. Lite mode's container backend (ADR-0003) is a Cloudflare Worker using Sandbox SDK 1.0: the Durable Object that starts a run's container, its `enableInternet: false`, the outbound handlers that decide every request a sandbox makes, and the model handler that injects the credential. That code runs in the Workers runtime, whose Container API (`ctx.container`, `interceptOutboundHttps`, `exec`) is a JavaScript API. Python Workers exist but have no Durable Object container binding; a Rust Worker (workers-rs) has none either.

Rejected alternatives:
- Python Worker: no Container API, so no Sandbox SDK.
- Rust via workers-rs: no Container API binding; the outbound handlers would still be JavaScript.
- A Python service on the node in place of the Worker: then lite mode is not the code the live demo deploys, which ADR-0003 requires.

## Decision

- The Worker in `workers/sandbox/` is TypeScript, strict, checked with `tsc --noEmit`. It is the only TypeScript in AMP; everything that does not have to run in the Workers runtime stays Python (the `ContainerBackend` client in `amp_sandbox.container`, the scenarios, the tests that drive it).
- It has no runtime dependency: the Container API is the runtime's, and request checking is hand-written in `src/protocol.ts`. `@cloudflare/sandbox` (file helpers and bucket mounts) is not used, because commands' stdin and stdout carry everything the backend moves.
- Dev dependencies are exact pins in `package.json` with `package-lock.json` (wrangler, workers types, TypeScript, Node types), installed only with `npm ci`; Node 22 (`.node-version`).
- The pure parts (`protocol.ts`, `events.ts`, `model.ts`) have tests on Node's own test runner, without a test framework. The Worker as a whole is proven at the `SandboxBackend` seam by the T2 contract suite and the egress test under `wrangler dev`.
- The model handler holds the credential in lite mode, so `workers/` is reviewed like the key proxy: Renovate's automerge stays off for it (a rule in `renovate.json`).

## Consequences

- AMP has a third toolchain, limited to one directory: Node, npm and wrangler. Lite mode needs Node 22 on the machine; full mode does not.
- The Worker cannot use the Rust secret type of ADR-0005. The credential exists only as a Worker secret (a dummy locally, passed to `wrangler dev`), is set on one header of upstream requests and is never logged or returned.
- A second Worker (the live demo's page, limits and kill switch, #22) joins the same directory and toolchain instead of starting another.
