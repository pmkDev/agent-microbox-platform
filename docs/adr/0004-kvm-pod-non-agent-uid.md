# ADR-0004: A pod with /dev/kvm, microbox under a non-agent UID

- Status: accepted (owner decision, Philipp)
- Date: 2026-12-19
- Spec: [Setup and teardown](../spec/amp.md#setup-and-teardown), [Modes, platforms and machine](../spec/amp.md#modes-platforms-and-machine)

## Context

In full mode, microbox runs inside a Kubernetes Job pod. `msb` needs `/dev/kvm` but no TAP device, no `/dev/net/tun` and no `CAP_NET_ADMIN`: its network stack runs in user space, and the box's egress leaves as ordinary sockets in the pod's network namespace, subject to NetworkPolicy. A pod with `/dev/kvm` is still more powerful than a normal pod, because it can create virtual machines and reaches the host's KVM interface.

GHSA-f3h3-89r5-8qjq (private) in agent-microbox: the agent UID must differ from the host UID running microbox.

## Decision

- The Job pod gets `/dev/kvm` through a KVM device plugin. It is not privileged and gets no added capabilities.
- microbox runs in the pod as a UID that differs from the guest agent UID (e.g. 10001), set through the pod's security context.
- A test fails the deployment when the two UIDs are equal. The `SandboxBackend` contract suite checks the same for the microVM backend.
- That the container runtime's default seccomp and AppArmor profiles allow libkrun is verified in block 1. Any deviation from those defaults is a new decision.

## Consequences

- Full mode in AMP depends on the advisory's fix in agent-microbox before block 1 relies on it.
- Only Job pods for runs get `/dev/kvm`; every other pod stays a normal pod.
- The host's KVM interface is part of the attack surface of every run, as it is for agent-microbox on any host.
