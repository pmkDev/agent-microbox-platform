# ADR-0002: The model path: forwarder, PII service, key proxy

- Status: accepted (owner decision, Philipp)
- Date: 2026-12-19
- Spec: [Solution](../spec/amp.md#solution), [Components](../spec/amp.md#components), [Repository and the contract with agent-microbox](../spec/amp.md#repository-and-the-contract-with-agent-microbox)

## Context

Every model call must be pseudonymized, attributed to a run and authenticated with a credential the caller never sees. A boxed agent cannot reach in-cluster services as-is: under microsandbox 0.8.4 the DNS forwarder refuses names ending in `.local`, and rebind protection turns any answer in a private range into NXDOMAIN.

Rejected routes:
- Disabling rebind protection: weakens every name the box resolves.
- A port-free CIDR allow for the cluster network: agent-microbox's INV-10 forbids it.
- A public tunnel to the PII service: puts the model path on the internet and needs public authentication.
- A bypass, letting the agent call the model API directly with a microbox placeholder key: a second path to the model with no pseudonymization and no run identity.

## Decision

- Each run's Job pod has a **forwarder** on loopback. The box reaches it as `host.microsandbox.internal:<port>` through a typed host-service rule with a CA scoped to that upstream, added to agent-microbox by its own ADR and contract test.
- The forwarder drops the agent's authentication, adds `X-Run-Id` and the pod's projected, audience-bound service-account token, and passes the call to the **PII service**.
- The PII service pseudonymizes the request and re-identifies the response, also while it streams, and passes the call to the **key proxy**.
- The key proxy is the only component that holds a real credential. It injects it and reaches only its configured upstream.
- The agent holds a dummy key only. The RAG agent enters at the PII service with its in-cluster identity.
- NetworkPolicies: forwarder egress only to the PII service; key proxy ingress only from the PII service, egress only to the upstream.

## Consequences

- Blocks 5 and 6 wait for the host-service rule and an AMP profile in agent-microbox.
- Every hop speaks the Messages API, so one conformance suite covers any chain of hops.
- A per-run placeholder token through microbox's secret mechanism is a later upgrade of the identity design, not part of this decision.
