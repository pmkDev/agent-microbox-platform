# ADR-0011: /dev/kvm through a device plugin; run pods under restricted Pod Security and the runtime's default profiles

- Status: accepted (maintainer decision, 2026-12-20; implements ADR-0004, T2 green on 2026-12-20)
- Date: 2026-12-20
- Spec: [Setup and teardown](../spec/amp.md#setup-and-teardown), [Facts to verify during implementation](../spec/amp.md#facts-to-verify-during-implementation); ticket #18

## Context

ADR-0004 decided that a run's Job pod gets `/dev/kvm` through a KVM device plugin, is not privileged and gets no added capabilities, and that block 1 verifies that the container runtime's default seccomp and AppArmor profiles allow libkrun. The run namespace `amp-runs` enforces the restricted Pod Security Standard. Something has to put `/dev/kvm` into a pod without `privileged: true` or a `hostPath` volume, both of which restricted forbids.

## Decision

- **The device plugin is [generic-device-plugin](https://github.com/squat/generic-device-plugin) 0.2.0**, pinned by digest (`deploy/charts/amp-kvm-device-plugin`), configured for one device, `/dev/kvm`, as the extended resource `devic.es/kvm` (count 4 per node; the domain is passed explicitly, because the default changed between releases). It is the only privileged AMP workload: it needs the host's `/dev` and the kubelet's device-plugin socket directory. It runs in `kube-system`, not in an AMP namespace, runs no AMP code and holds no credential. Release `amp-kvm-device-plugin`, installed only in full mode.
- **A run pod meets restricted Pod Security** (`amp_sandbox.microvm.job_manifest`; `test_microvm_config.py` checks it on the manifest): `runAsNonRoot`, `seccompProfile: RuntimeDefault`, `appArmorProfile: RuntimeDefault`, every container with `allowPrivilegeEscalation: false`, all capabilities dropped, a read-only root filesystem, and only `configMap`, `secret`, `projected` and `emptyDir` volumes. The `microbox` container requests `devic.es/kvm: 1`; the kubelet passes the device node in with the host's owner and mode, and the pod's `supplementalGroups` holds the GID that owns `/dev/kvm` on the host (`./setup` reads it; 0 means none, for a world-writable device as on CI runners). No other container gets the device.
- **libkrun runs under the runtime's default profiles**, with no Localhost or Unconfined profile. microsandbox 0.8.4's runtime needs no namespace, mount or capability: its file system passthrough stores ownership in extended attributes because the host process lacks `CAP_CHOWN` and `CAP_MKNOD`, and its network stack runs in user space (ADR-0004). The T2 test `test_libkrun_runs_under_the_runtime_default_seccomp_and_apparmor_profiles` runs a box and checks, from the runner's own `/proc/self`, that a seccomp filter is installed (mode 2) and that the process carries an AppArmor label other than `unconfined` where the host has AppArmor; the contract suite passing on the same pods is the proof that libkrun works under them.
- If T2 shows that a default profile blocks libkrun, the fix is a Localhost profile that adds exactly what is missing, recorded by amending this ADR, never `Unconfined` and never `privileged`.

## Consequences

- Full mode adds one third-party privileged DaemonSet to the trusted computing base. Its image is pinned by digest and moves only through a reviewed pin (Renovate, 3 days minimum age).
- The host's KVM interface is reachable from every run pod's `microbox` container, as ADR-0004 states; the plugin's count bounds how many run pods hold it at once on a node.
- The fact "libkrun works under the pod's seccomp and AppArmor defaults" in the spec's list is settled: `t2-microvm-backend` passed on 2026-12-20 on a GitHub-hosted ubuntu-24.04 runner (k3s with containerd's default seccomp and AppArmor profiles; the runner's process had a seccomp filter and an AppArmor label other than unconfined), the contract suite and this test included ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50618627532)).
