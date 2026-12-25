# ADR-0002: The model path: forwarder, PII service, key proxy

- Status: accepted (maintainer decision)
- Date: 2026-12-19
- Amended: 2026-12-20, the PII service's internal endpoint `/amp/v1/pseudonymize` (below)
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
- The key proxy is the only component that holds a real credential. It injects it and reaches only its configured upstream. (Amended 2026-12-23, ticket #49: with real Claude on a local cluster a second container in the key proxy's pod, the **token refresher**, holds the pod's identity token, exchanges it, and holds each short-lived Anthropic token until it has handed it over. The key proxy stays the only component that uses a real credential, and this way nothing else on a local cluster ever has one: [ADR-0006](0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key). Amended 2026-12-24, ticket #50: with one's own API key, the other way to real Claude, that is not so: the key is also in a Secret, `amp/amp-own-api-key`, so in the cluster's datastore, and whoever may read Secrets in `amp` has it. Only the key proxy's pod mounts it: [ADR-0006](0006-no-real-credential-on-developer-machine.md#amendment-2026-12-24-ones-own-api-key-on-the-local-cluster).)
- The agent holds a dummy key only. The RAG agent enters at the PII service with its in-cluster identity.
- NetworkPolicies: forwarder egress only to the PII service; key proxy ingress only from the PII service, egress only to the upstream.

## Consequences

- Blocks 5 and 6 wait for the host-service rule and an AMP profile in agent-microbox.
- Every hop speaks the Messages API, so one conformance suite covers any chain of hops.
- A per-run placeholder token through microbox's secret mechanism is a later upgrade of the identity design, not part of this decision.

## Amendment 2026-12-20: `/amp/v1/pseudonymize`

The RAG agent must trace its calls in Langfuse with only pseudonymized text (spec user story 33), but it never sees what the model saw: it sends clear text into the PII service and gets clear text back. Pseudonymizing in the agent itself would need the session's mapping, which never leaves the PII service.

- The PII service has one endpoint besides the Messages API paths: `POST /amp/v1/pseudonymize`. It takes texts (`{"texts": [...]}`, at most 64 strings of at most 100,000 characters) and returns them pseudonymized with the session's pseudonyms, plus counts per entity type, so the trace holds exactly what the model received.
- It is internal and for the RAG agent only: the same authentication (a service-account token checked by TokenReview), session and limits as a model call; a forwarder gets `403 permission_error`. It never reaches the key proxy, it returns no mapping and no clear value, and its detections count in the same metrics.
- It is not a second path to the model: nothing it receives goes upstream. What it adds is a way for the RAG agent to learn the pseudonyms of values it already holds, in its own session; a forwarder, whose agent runs in a box, cannot use it.

## Amendment 2026-12-25: `/amp/v1/run-log`

The PII service has a second endpoint of its own: the sandbox service fetches there what a run's model traffic said ([ADR-0017](0017-run-log-from-the-model-traffic.md)). It hands out clear text, so only the sandbox service's account may call it, and that account may call nothing else.

## Amendment 2026-12-25: `/amp/v1/process-records`

A forwarder hands the reports of its box's process recorder to a third endpoint of the PII service, for the run log ([ADR-0017](0017-run-log-from-the-model-traffic.md#amendment-2026-12-25-process-starts)). Only a forwarder may call it, for its own run. The reports are no model call: they pass neither the PII detector nor the key proxy, and go nowhere but into the record that the sandbox service fetches.
