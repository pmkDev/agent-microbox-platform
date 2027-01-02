# ADR-0019: A repository's checks run in a second sandbox, from the start commit's commands, and report through their patch

- Status: accepted (maintainer decision, 2026-12-25, for the merge of [#107](https://github.com/pmkDev/agent-microbox-platform/pull/107); that checks run in a second box without model and egress, from the start commit's command, and report as a file in the box's patch is the spec's; how it is built was decided with ticket [#54](https://github.com/pmkDev/agent-microbox-platform/issues/54))
- Date: 2026-12-25
- Spec: [Checks](../spec/repository-runs.md#checks-1); builds on [ADR-0004](0004-kvm-pod-non-agent-uid.md), [ADR-0012](0012-microvm-run-pods-fetch-their-image.md), [ADR-0015](0015-versioned-run-interface.md), [ADR-0018](0018-repository-config.md) and agent-microbox's INV-11, INV-31 and INV-32

## Context

An agent says that its patch works, and nobody has to believe it. The platform runs the repository's own tests on the patch. The patch is untrusted: it can change the tests, the file that names the test command, and agent-microbox's project policy `.microbox.toml`, which can open hosts and run hooks outside the box.

## Decision

- **A check box is a second sandbox of the run's backend,** started from the same request with the agent's patch. In full mode it is a second Job and pod. The first one is gone by then, so nothing of the agent's box is left but the patch.
- **What a check box can reach is not configurable.** The runner gives it agent-microbox's `offline` profile, whatever the agent definition's profiles are. Its pod has no forwarder, no projected token, no certificate, the namespace's default service account, and the label `app.kubernetes.io/component: check`, which no NetworkPolicy lets reach the PII service. So the model is out of reach in the box, in the pod and in the cluster's network. The pod keeps public HTTPS for microbox's image and toolchains (ADR-0012).
- **Commands, toolchains and size come from the start commit.** microbox gets a commit that exists only in the pod: the start commit, the patch, AMP's directory with the commands, and a `.microbox.toml` of AMP's with nothing but the box's size. So no egress, secret or hook of the repository applies to a check box, neither the patch's nor the start commit's. The commands see the `.microbox.toml` that the agent left.
- **The report is a file in the box's patch** (INV-31). A shell script in the box runs the commands one after the other, keeps the end of what each prints, then puts the workspace back as it was and writes the report, so that what a build leaves (large files, links) does not get the patch refused (INV-32). AMP reads the report as untrusted data; the rest of that patch is dropped.
- **All checks of a run share one box and one time limit,** the platform's wall-clock limit once more. The script stops the check that runs when the time is used up, and leaves the box enough time to report. So a check that takes too long has a result and keeps its output.
- **Results are facts of their own.** The run has a list `checks`, each with one of `passed`, `failed`, `timed_out` and `error`; what they printed is the output `checks`. The run's `status` stays agent-microbox's, about the agent, and is `running` until the checks have ended. `amp` exits with 0 only when both are good, and with 20 when only the checks are not.
- **Without a patch there is nothing to check.** An agent that failed or changed nothing has no checks run.

Rejected:

- **The checks in the agent's box, after the agent.** What the agent left behind could make them pass.
- **One box per check.** Each costs a boot, the image and the toolchains again; the spec asks for a box that is fresh of the agent, not of the check before. A check can disturb the next one of its own repository, as in any CI job.
- **Another run status for a patch that does not pass.** The agent did succeed, and callers map the status to agent-microbox's exit codes.
- **The output in the run itself.** A list of runs would carry up to 512 KiB for each.

## Amendment 2026-12-25: the time limit is the run's

- Status: accepted (maintainer decision, 2026-12-25, for the merge of [#113](https://github.com/pmkDev/agent-microbox-platform/pull/113); that a run can have up to 60 minutes is the spec's; that the limit holds for each of its boxes was decided with ticket [#58](https://github.com/pmkDev/agent-microbox-platform/issues/58))

Since [#58](https://github.com/pmkDev/agent-microbox-platform/issues/58) a caller can give a run a time limit of its own, up to 60 minutes. The check box has the same limit once more, where the decision above says the platform's. microbox's own wall clock of 30 minutes would end such a box before its script reports, so the `.microbox.toml` that AMP writes for it names the longer time too.

## Consequences

- A run with checks takes up to twice its time limit, and a second download of the image and the toolchains until [#63](https://github.com/pmkDev/agent-microbox-platform/issues/63).
- Code under test can fake its own result. The second box only removes what the agent left behind; the spec accepts that, and the patch is still to be read.
- A repository whose tests need the network, a service or a hook fails its checks. (Until 2026-12-25 its `.microbox.toml` could allow them for the agent; now such a repository does not run at all: [ADR-0018](0018-repository-config.md#amendment-2026-12-25-a-repository-has-no-hooks-and-opens-no-hosts).)
- Lite mode runs the checks in a second container ([ADR-0021](0021-lite-modes-toolchains-are-in-its-image.md)); until [#206](https://github.com/pmkDev/agent-microbox-platform/issues/206) it refused a repository with an `.amp.toml`.

## Amendment 2027-01-02: the images come from the image store

Since [ADR-0022](0022-image-store.md) a check box takes its image and toolchains from the node's image store, like the agent's box: its pod reaches no public address, and nothing is downloaded a second time.
