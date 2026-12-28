# ADR-0011: /dev/kvm through a device plugin; run pods under restricted Pod Security and the runtime's default profiles

- Status: accepted (maintainer decision, 2026-12-20; implements ADR-0004, T2 green on 2026-12-20)
- Date: 2026-12-20
- Amended: 2026-12-24, one claim for the hand-over storage (ticket [#52](https://github.com/pmkDev/agent-microbox-platform/issues/52), below); 2026-12-25, the package fetch writes into its own directory of it (ticket [#55](https://github.com/pmkDev/agent-microbox-platform/issues/55), below)
- Spec: [Setup and teardown](../spec/amp.md#setup-and-teardown), [Facts to verify during implementation](../spec/amp.md#facts-to-verify-during-implementation); ticket #18

## Context

ADR-0004 decided that a run's Job pod gets `/dev/kvm` through a KVM device plugin, is not privileged and gets no added capabilities, and that block 1 verifies that the container runtime's default seccomp and AppArmor profiles allow libkrun. The run namespace `amp-runs` enforces the restricted Pod Security Standard. Something has to put `/dev/kvm` into a pod without `privileged: true` or a `hostPath` volume, both of which restricted forbids.

## Decision

- **The device plugin is [generic-device-plugin](https://github.com/squat/generic-device-plugin) 0.2.0**, pinned by digest (`deploy/charts/amp-kvm-device-plugin`), configured for one device, `/dev/kvm`, as the extended resource `devic.es/kvm` (count 4 per node; the domain is passed explicitly, because the default changed between releases). It is the only privileged AMP workload: it needs the host's `/dev` and the kubelet's device-plugin socket directory. It runs in `kube-system`, not in an AMP namespace, runs no AMP code and holds no credential. Release `amp-kvm-device-plugin`, installed only in full mode.
- **A run pod meets restricted Pod Security** (`amp_sandbox.microvm.job_manifest`; `test_microvm_config.py` checks it on the manifest): `runAsNonRoot`, `seccompProfile: RuntimeDefault`, `appArmorProfile: RuntimeDefault`, every container with `allowPrivilegeEscalation: false`, all capabilities dropped, a read-only root filesystem, and only `configMap`, `secret`, `projected` and `emptyDir` volumes (amended 2026-12-24: and one `persistentVolumeClaim`, below). The `microbox` container requests `devic.es/kvm: 1`; the kubelet passes the device node in with the host's owner and mode, and the pod's `supplementalGroups` holds the GID that owns `/dev/kvm` on the host (`./setup` reads it; 0 means none, for a world-writable device as on CI runners). No other container gets the device.
- **libkrun runs under the runtime's default profiles**, with no Localhost or Unconfined profile. microsandbox 0.8.4's runtime needs no namespace, mount or capability: its file system passthrough stores ownership in extended attributes because the host process lacks `CAP_CHOWN` and `CAP_MKNOD`, and its network stack runs in user space (ADR-0004). The T2 test `test_libkrun_runs_under_the_runtime_default_seccomp_and_apparmor_profiles` runs a box and checks, from the runner's own `/proc/self`, that a seccomp filter is installed (mode 2) and that the process carries an AppArmor label other than `unconfined` where the host has AppArmor; the contract suite passing on the same pods is the proof that libkrun works under them.
- If T2 shows that a default profile blocks libkrun, the fix is a Localhost profile that adds exactly what is missing, recorded by amending this ADR, never `Unconfined` and never `privileged`.

## Consequences

- Full mode adds one third-party privileged DaemonSet to the trusted computing base. Its image is pinned by digest and moves only through a reviewed pin (Renovate, 3 days minimum age).
- The host's KVM interface is reachable from every run pod's `microbox` container, as ADR-0004 states; the plugin's count bounds how many run pods hold it at once on a node.
- The fact "libkrun works under the pod's seccomp and AppArmor defaults" in the spec's list is settled: `t2-microvm-backend` passed on 2026-12-20 on a GitHub-hosted ubuntu-24.04 runner (k3s with containerd's default seccomp and AppArmor profiles; the runner's process had a seccomp filter and an AppArmor label other than unconfined), the contract suite and this test included ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/50618627532)).

## Amendment 2026-12-24: one claim for the hand-over storage

For [Workspace hand-over](../spec/repository-runs.md#workspace-hand-over), ticket [#52](https://github.com/pmkDev/agent-microbox-platform/issues/52). A run's workspace came in the run's ConfigMap, which Kubernetes caps at 1 MiB. A real repository is larger, so it needs another way from the sandbox service into the run pod.

- **A run pod may mount one `persistentVolumeClaim`**, `amp-runs/amp-handover`, besides the four kinds above. Only its `microbox` container mounts it, read-only, and only the one directory that belongs to its own run (`subPath`). `test_microvm_config.py` checks all of this on the manifest. Everything else in the decision stays.
- **Behind the claim is a directory of the node**, `/var/lib/amp-handover`, as a `hostPath` PersistentVolume that the sandbox service's chart creates. The service claims the same directory in its own namespace, where it writes ([microVM backend](../microvm-backend.md#the-hand-over-storage)).

What this means for security:

- **Restricted Pod Security no longer shows the whole picture.** It still refuses a `hostPath` in a run pod, but it does not look behind a claim. That run pods reach no other directory of the node now rests on who may create a PersistentVolume: whoever installs the charts. The sandbox service may not, and a run pod holds no token that the API server accepts.
- **The box gains nothing.** The runner checks the commit out into the pod's own volume and gives microbox that; nothing of the storage is mounted in the box. Whoever breaks out of the box into the `microbox` container can read that run's own workspace, which the box already held, and cannot write it.
- **Whoever can create pods in `amp-runs` can read and change every repository that waits**, by mounting the whole claim as the service's UID. The volume's access mode does not prevent that. Only the sandbox service and the administrators of the cluster can create pods there, and both reach the repositories anyway.

Rejected, because each widens a permission:

- A volume per run: the service would need the right to create PersistentVolumes, and with it could reach any directory of the node.
- A download from the sandbox service: run pods would need a way through the NetworkPolicy to the service that starts and kills runs.
- Copying it in with `pods/exec`: the service could run commands in every run pod.

k3s's storage class, local-path, needs no permission but gives every claim a directory of its own, so two namespaces cannot share one.

## Amendment 2026-12-25: the package fetch writes into its own directory

- Status: accepted (maintainer decision, 2026-12-26) with [ADR-0020](0020-package-fetch.md) (ticket [#55](https://github.com/pmkDev/agent-microbox-platform/issues/55))

Until now no pod in `amp-runs` wrote to the hand-over storage. The pod of the [package fetch](0020-package-fetch.md) does, because its result has to reach two later pods.

- **It mounts two directories of the claim** (`subPath`), both of this one fetch: the lockfiles, read-only, and an empty one for the packages, writable. (Added 2026-12-28: and the [package cache](0020-package-fetch.md#amendment-2026-12-28-packages-are-kept-for-later-runs), read-only.) `test_microvm_config.py` checks it on the manifest.
- **Run pods stay read-only.** The `microbox` container of the agent's box and of the check box mounts the packages' directory of its own run besides its workspace. No box sees either.
- **The claim's access mode still says `ReadOnlyMany`.** Kubernetes uses it to match a claim with a volume and does not enforce it on a `hostPath`. What a pod can write is set by the mount's `readOnly` and by the directory's owner and mode: only a fetch's own directory is writable for the pods' group.
- **What a taken-over fetch could do there:** fill the node's disk up to its deadline of 15 minutes, because a `hostPath` has no quota. It could also make a subdirectory there that the sandbox service may not empty: the service then cannot delete the packages, the run ends as `internal_error`, and what lies there stays until `./teardown`. It cannot reach another run's directory. The runners check every file's hash before they use it.
