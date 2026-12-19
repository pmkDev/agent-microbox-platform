# ADR-0005: Rust for credential-path components

- Status: accepted (owner decision, Philipp)
- Date: 2026-12-19
- Spec: [Languages and toolchains](../spec/amp.md#languages-and-toolchains), [Components](../spec/amp.md#components)

## Context

New AMP services are Python. The key proxy and the forwarder are different: they sit in the credential path, do little (accept the Messages API, swap authentication, stream SSE through), and need no Python ecosystem. They should run in images without a shell or interpreter.

Rejected alternatives:
- Python: needs an interpreter in the image and a larger runtime than the component needs.
- Go: yields small static binaries too, but adds a third toolchain and coding standard with no reuse from agent-microbox.

## Decision

- Components in the credential path that need no Python ecosystem, today the key proxy and the forwarder, are written in Rust.
- They follow agent-microbox's coding standards: `unsafe` forbidden, clippy with warnings as errors.
- Secret values are wrapped in a type that never prints them and wipes them from memory on drop.
- Their images are distroless or `scratch`, non-root, with a read-only root filesystem.
- `cargo-deny` (advisories, licenses, sources) is a required check, and Renovate never automerges these crates.

## Consequences

- AMP has two toolchains: Python (uv, ruff, pyright, pytest) and Rust.
- The PII service stays Python, because Presidio and spaCy are Python.
- A new credential-path component starts in Rust unless it needs the Python ecosystem; that exception is then argued in its own ADR.
