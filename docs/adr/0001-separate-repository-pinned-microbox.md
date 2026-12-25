# ADR-0001: Separate repository, agent-microbox as a pinned release

- Status: accepted (maintainer decision)
- Date: 2026-12-19
- Spec: [Repository and the contract with agent-microbox](../spec/amp.md#repository-and-the-contract-with-agent-microbox)

## Context

agent-microbox is a focused Rust CLI whose value is a small trusted computing base and a short list of security invariants. AMP adds Python services, Helm charts, Kubernetes, Cloudflare Workers and a live demo. Building AMP inside agent-microbox would grow that trusted computing base and mix two review regimes in one repository.

The name AMP collides with Sourcegraph Amp, and "microbox" with Microbox GmbH.

## Decision

- AMP lives in its own repository, `pmkDev/agent-microbox-platform`. Its description spells out the full name, and the README states that it is an independent personal project, not affiliated with Microbox GmbH.
- agent-microbox is consumed as a pinned release: a signed `microbox` CLI artefact, its signed images and its compiled-in profiles.
- A profile change is a pull request and a release in agent-microbox; AMP then raises its pin.
- Agent definitions (image, profiles, secret source) are reviewed files in AMP, read from deployed configuration (a Helm-rendered ConfigMap), never from request input. This extends agent-microbox's INV-11 one level up.
- Per-workspace allowlists stay in each workspace's `.microbox.toml` at the base commit. (Amended 2026-12-25, ticket #106: there are none. A repository that names hosts there does not run: [ADR-0018](0018-repository-config.md#amendment-2026-12-25-a-repository-has-no-hooks-and-opens-no-hosts).)

## Consequences

- AMP never changes agent-microbox directly. Each thing AMP needs there is a prerequisite ticket in agent-microbox, linked as "blocked by" from the AMP ticket that needs it: the fix for GHSA-f3h3-89r5-8qjq (private), a signed CLI artefact, a typed host-service rule and an AMP profile.
- Raising the microbox pin is a reviewed change: Renovate never automerges the microbox or `msb` pins.
- Every AMP claim about the box rests on agent-microbox's invariants and tests at the pinned version.
