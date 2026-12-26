# Spec: Repository runs

Status: draft
Date: 2026-12-23

The design comes from the brainstorming and grilling sessions of 2026-12-22 and 2026-12-23 with the maintainer. It extends [AMP](amp.md) and builds on [agent-microbox](https://github.com/pmkDev/agent-microbox) without weakening any of its security invariants. Terms are as in [GLOSSARY.md](../../GLOSSARY.md); new terms are defined under [Terms](#terms).

## Problem Statement

AMP runs coding agents safely, but only on its own small scenario workspace. I cannot use it for real work, and it cannot work on its own code:

- A workspace may be at most 768 KiB in full mode, history included. AMP's own repository is about 2 MB.
- The agent images hold no language toolchain besides Node, so an agent cannot build or test a Rust or Python repository. Many repositories, AMP's included, need several toolchains at once.
- Real Claude is available only in CI and in the live demo. On my own machine I have the mock model or Ollama.
- A run returns a patch, and nothing checks whether the patch works.
- I cannot see which tools an agent called or which commands ran because of it, neither during the run nor afterwards.
- Every run downloads its images again, nothing deletes old runs, and I can only stop all runs, not one.
- Two runs cannot be compared later, because nothing records which image, model and configuration a run used.

## Solution

One command gives a task and a local repository to AMP and returns a tested patch:

1. The command takes the repository's last commit, or any commit I name, and hands it to the platform.
2. The platform reads the repository config from that commit: which toolchains it needs and how it is tested.
3. It downloads the packages the lockfiles name, without executing any package's code.
4. The agent works in a fresh box with its toolchains and packages, and without internet. It reaches only the model.
5. The platform runs the repository's checks on the patch in a second fresh box that cannot reach the model.
6. I get the patch, the check results and the run log. A second command puts the patch on a new local branch.

The mock model stays the default, so anyone can try this without an account. Real Claude is switched on deliberately, with short-lived federated tokens or with one's own API key.

Everything goes through one versioned run interface. The later factory (`agent-microbox-factory`, a repository of its own) uses only that interface; the platform knows nothing about the factory.

## User Stories

### Starting a run

1. As a developer, I want to give a task to a local repository with one command, so that I do not have to write any glue around an agent.
2. As a developer, I want the run to use my repository's last commit by default, so that uncommitted work never slips into a run unnoticed.
3. As a developer, I want to name any other commit as the start commit, so that I can repeat a task on an older state.
4. As a developer, I want the command to say that uncommitted changes are left out, so that I am not surprised by the result.
5. As a developer, I want to use private repositories without giving the platform access to GitHub, so that no repository credential enters it.
6. As a developer, I want repositories up to 100 MB in full mode, so that real projects fit.
7. As a developer, I want a clear message with the measured size and the limit when a repository is too large, so that I know what to do.
8. As a security reviewer, I want only the start commit to be handed over by default, without older history, so that a secret in an old commit does not reach the box.
9. As a developer, I want to set a run's time limit, 30 minutes by default and at most 60, so that longer tasks can finish.
10. As a developer, I want an agent that works quietly not to be stopped as idle, so that only a stuck agent ends early.

### Repository config, toolchains and packages

11. As a repository owner, I want one small reviewed file in my repository to name its toolchains and its test command, so that AMP needs to know nothing about my language.
12. As a security reviewer, I want that file to be read from the start commit only, so that an agent cannot change its own rules or its own test command.
13. As a repository owner, I want to combine any toolchains, for example Rust, Python and Node, so that a repository with several languages works without a special image.
14. As a repository owner, I want to name the exact toolchain version I need, so that a run uses the version my repository pins.
15. As a repository owner, I want a run to stop at once and list the available versions when mine is missing, so that it never silently uses another one.
16. As a security reviewer, I want every toolchain bundle to be signed, pinned by digest and verified before each use, so that a repository can choose a toolchain but never bring its own.
17. As a security reviewer, I want toolchains to be copied into the box, so that the rule against host mounts keeps holding without an exception.
18. As a security reviewer, I want packages to come only from the lockfile, checked against its hashes, so that the supply chain is limited to what was reviewed.
19. As a security reviewer, I want no package code to run while the network is open, so that a malicious install script has nowhere to send anything.
20. As a developer, I want install scripts to run later in the box, offline, so that most packages still work.
21. As a developer, I want a failed offline installation to name the package, so that I can tell this limit from a bug.
22. As a developer, I want a run to end with a concrete message when the agent needs a package outside the lockfile, naming the package, the version if known and the reason, so that I can decide and start again.
23. As a repository owner, I want the config to have a reserved place for packages that may run their scripts online, each with a reason, so that such an allowlist can be added later without a new format.
24. As a developer, I want images, toolchains and packages to be cached locally, so that later runs start faster.
25. As a security reviewer, I want only the platform to write to that cache, and every image and toolchain to be verified again on every run, so that one run cannot poison the next.

### Checks

26. As a developer, I want the platform to run my repository's test command itself, so that I do not have to believe the agent.
27. As a developer, I want the checks to run in a second, fresh box, so that nothing the agent left behind can make them pass.
28. As a security reviewer, I want the check box to have no model access and no internet, so that the code under test reaches nothing.
29. As a developer, I want to see the output of a failed check, so that I can judge the patch.
30. As a developer, I want a patch whose checks failed to be kept but clearly marked as not passing, so that I can still use a good start.
31. As the factory's author, I want results as a list of named checks, so that later kinds of proof, such as a regression proof, need no new interface.

### Following and ending a run

32. As a developer, I want to follow a run live, with every tool call the agent makes, so that I see what it does.
33. As a developer, I want to join a run late and still get its events from the start, so that I miss nothing.
34. As a security reviewer, I want the platform to write the run log from the model traffic, so that an agent cannot leave out or invent an entry about its conversation with the model.
35. As a developer, I want to see every command that a script or tool started on its own, not only the agent's own tool calls, so that nothing that ran in the box is hidden from me.
36. As a developer, I want these commands shown as a tree below the tool call that caused them, so that I can tell what `npm test` really did.
37. As a security reviewer, I want the agent to be unable to switch off, change or invent process records, so that I can rely on them when a run looks suspicious.
38. As a developer, I want a run to say so when process records are missing or were dropped, so that I never mistake a gap for silence.
39. As a developer, I want to stop a single run, so that one bad run does not cost me the others.
40. As a developer, I want a stopped run to keep its log, so that I can see why I stopped it.

### Results

41. As a developer, I want every run to leave its patch, check results, check output and run log together in one place, so that I find everything about it.
42. As a developer, I want results to survive a restart of the cluster and of my machine, so that a reboot does not cost me my evidence.
43. As a developer, I want the full run log to stay on my machine, so that source code and command output are not spread further.
44. As a privacy reviewer, I want Langfuse to receive only the pseudonymized form, so that the existing privacy rule keeps holding.
45. As a developer, I want a command that puts a run's patch on a new local branch, so that I can review it and open the pull request myself.
46. As a developer, I want that command to leave my current branch and my uncommitted work untouched, so that trying a patch is safe.
47. As the factory's author, I want every run to record its factory state, so that runs can be compared and repeated later.
48. As an operator, I want the small facts of a run to be kept forever, so that comparisons over time stay possible.
49. As an operator, I want large logs to be deleted after 90 days, adjustable, so that the disk does not fill up.

### Real Claude on the local machine

50. As a newcomer, I want everything to run with the mock model and no account, so that I can try AMP at no cost.
51. As a newcomer, I want to switch on real Claude with one command and my own API key, so that I can see a real agent quickly.
52. As the maintainer, I want real Claude without a stored key, through short-lived tokens my cluster obtains with its own identity, so that no long-lived credential is on my machine.
53. As the maintainer, I want that access bound to its own workspace at Anthropic with a monthly limit of $20 to start with, so that a mistake stays cheap.
54. As a security reviewer, I want the credential to exist only on the key proxy's side in both cases, so that no other component and no box ever sees it.
55. As an operator, I want to see which upstream is active and to switch back to the mock model with one command, which removes the credential, so that I am never unsure whether a run costs money.

### Working on AMP itself, lite mode and the factory

56. As the maintainer, I want AMP to solve a small real ticket of its own repository, so that the claim "it can work on itself" is proven.
57. As a developer without KVM, I want repository runs in lite mode too, so that I can use them with Docker.
58. As a security reviewer, I want lite mode to keep saying that containers isolate less than microVMs, so that nobody mistakes one for the other.
59. As the factory's author, I want to start, follow and stop runs and fetch their results through one versioned interface, so that the factory needs no knowledge of AMP's insides.

## Implementation Decisions

### Terms

- **Repository run:** a run on a repository the caller hands over, as opposed to a scenario run.
- **Start commit:** the commit a repository run starts from. It is the run's base commit.
- **Repository config:** the reviewed file at the repository's root, read from the start commit, that names toolchains and checks.
- **Toolchain bundle:** one signed, versioned package holding one language's tools, copied into a box.
- **Package fetch:** the step that downloads locked packages without executing their code.
- **Check:** a named command the platform runs on the patch, with its result.
- **Run log:** the ordered record of a run's model messages, tool calls and process starts, written by the platform.
- **Process start:** one program started in the agent's box, with its command line, parent process, time and exit code.
- **Process recorder:** the part of the agent image that reports process starts. It runs as root, outside the agent's reach.
- **Factory state:** the versions that determine a run's behaviour.

### Two layers and one interface

- AMP is the engine: it executes one run safely and records it. The factory, a later repository, decides which runs to start and judges them. Dependencies point only from the factory to AMP.
- The sandbox service's HTTP interface becomes that boundary. It gets a version. It covers: hand over a workspace, start a run, read a run, follow its events, stop it, and fetch its outputs.
- Events have a fixed, versioned schema with the run id and a sequence number, and can be read from any sequence number on. A later user interface only reads them.
- The interface stays reachable from the local machine only, as today. Login and remote access are not part of this spec.
- The scenario catalog keeps working through the same interface.

### Workspace hand-over

- The command line tool packs the start commit as a git bundle and hands it to the sandbox service, which keeps it in storage inside the cluster. The run pod reads it from there; it no longer travels in a ConfigMap.
- Default content is the start commit without its history. Full mode accepts up to 100 MB, lite mode keeps its 32 MiB for now.
- The storage is mounted into the run pod at most, never into a box. The box still receives a copy.

### Repository config

- One small TOML file at the root of the repository. It names the toolchains with exact versions and one or more checks, and it can raise limits with a reason. Unknown keys are errors.
- It is read from the start commit with the same rules as agent-microbox's project policy (INV-11), and like that policy it can only choose from what the platform offers.
- agent-microbox's own `.microbox.toml` in the start commit may set limits and toolchains only. With hooks, hosts, profiles or secrets in it the run ends before a box starts (added 2026-12-25, ticket #106, [ADR-0018](../adr/0018-repository-config.md#amendment-2026-12-25-a-repository-has-no-hooks-and-opens-no-hosts)).
- It reserves a key for packages allowed to run scripts online, with a required reason each. Setting it is an error until the feature exists.
- `devcontainer.json` is not read. It can ask for host folders, privileges and start commands, and it lets a repository bring its own image; both contradict ADR-0001.

### Toolchain bundles (agent-microbox)

- Each bundle holds one toolchain in one version, installs into a fixed directory of its own and can be combined with any other bundle. The first ones are Node with TypeScript support, Python and Rust, one or two versions each. PHP, Java, Go and C# follow as tickets of their own, outside this spec.
- Bundles are built in agent-microbox's CI, scanned, signed and pinned by digest like its images. microbox verifies them on the host and copies them into the box, owned by root and read-only for the agent.
- There is no host mount and no exception to INV-30. The base image stays one image per agent.
- A missing version ends the run before a box starts and lists the available versions.
- Companies can add their own bundles through a reviewed, documented path; a repository cannot.

### Package fetch

- It runs before the agent, in a pod of its own that holds no credential, no agent and no model access, and it receives only the lockfiles and manifests it needs.
- It executes no code from any package: no install scripts and no source builds. It keeps only files whose hash matches the lockfile.
- It is not a box, because only a patch may leave a box (INV-31). Its result is copied into the agent's box and the check box.
- NetworkPolicies cannot filter by host name, so this pod can reach any public HTTPS address. Because it runs no foreign code, this is an accepted limit and is documented as one.

### Checks

- After the agent has finished, a second box starts from the start commit, with the patch applied and the same toolchains and packages, but with no model access and no egress.
- Version 1 has one kind of check: a command from the repository config passes when it exits with 0. A run reports a list of checks, each with its name, command, result, duration and output.
- The check box returns its report as a file in its patch, as the coding scenario already does, so INV-31 holds.
- The run's agent status and its check results are separate facts. The command line tool exits with 0 only when both are good.
- The platform does not judge whether the checks cover the change. "First the failing test, then the fix" stays a working rule for agents.

### Run log

The run log has two sources, both outside the agent's control, joined into one record:

- **Model traffic.** Every model message, tool call and tool result passes the model path, where the platform records it. Nothing the agent prints is needed or trusted.
- **Process starts.** The process recorder reports every program started in the agent's box, also those a script or a tool starts on its own.
  - It uses the Linux audit subsystem of the box's kernel. eBPF tracing is not available there: the runtime's kernel is built without the tracing hooks it needs.
  - It is part of the signed agent image and starts as root before the entrypoint drops to the agent user. The agent has no capabilities and cannot gain any, so it cannot stop or change the recorder or its rules.
  - It sends its records out as they happen, through the host service the box already has for the model path. INV-10 and INV-31 stay as they are: no new opening, and no second artefact read out of the box.
  - Before the agent starts, the recorder registers once with the forwarder and gets a key for this run that only root can read. The forwarder accepts process records only with that key, so the agent cannot invent any.
  - If the recorder cannot register, the run does not start. If records are lost or the recorder ends early, the run log says so.
- The view is a tree: a tool call, below it the processes it started. The assignment to a tool call goes by process ancestry and time; where it is not certain, the entry is shown under the run and marked.
- The full log goes into the run's outputs. Langfuse receives the pseudonymized model traffic; command lines of process starts stay on the machine.
- Entries are written while the run goes on and are also sent as events.
- Repeated starts of the same program, such as a compiler's, are kept in full in the log and grouped in the view.
- An agent that works quietly is not idle. Beside it runs a loop that prints while a process of the agent does something, and only then ([ADR-0017](../adr/0017-run-log-from-the-model-traffic.md)): the box discards that output, but it counts as activity for the idle limit, and a stuck agent still runs into it.
- What the log cannot show is documented: work a program does inside itself without starting another program, a last tool call whose result was never sent back to the model, and anything after a full takeover of the box's kernel. The box's boundary does not depend on the log.
- The check box has no model path and no process recorder; its output is stored as described under [Checks](#checks).

### Outputs, factory state and retention

- A run's folder holds patch, check results, check output, run log, denial events, summary and factory state. It lies on persistent storage on the host.
- Prometheus and Langfuse get persistent storage too, so metrics and traces survive a restart.
- The factory state holds: the commit of AMP's configuration, the microbox version, the digests of agent image and toolchain bundles, the model, the agent definition, the skills and the start commit.
- Small facts (summary, check results, factory state) are kept forever. Patch, logs and check output are deleted after 90 days; the time is a setting. The denial events are kept too (added 2026-12-26, ticket #60): the exporter's counters and drift baselines are computed from them.
- Applying a patch happens on the developer's machine with hooks disabled (INV-33), on a new branch from the start commit, in a temporary bare repository without files, so the current checkout is never touched (corrected 2026-12-25, ticket #62: a separate worktree was planned, but checking files out there would run the developer's own filters on the agent's patch).

### Cache

- Images, toolchain bundles and packages are cached on the host. Only platform components write to it. Boxes never see it; they receive copies.
- Signatures and digests are verified on every run, also on a cache hit.
- This revises ADR-0012's decision that every run pod fetches its image itself.

### Real Claude

- The mock model stays the default upstream. Switching the upstream is an explicit command, and the active upstream is shown before each run starts.
- **Keyless:** the cluster's own identity is exchanged for short-lived tokens through Anthropic's Workload Identity Federation, with an uploaded public key set, because the cluster is not reachable from the internet. It has its own federation rule, service account and workspace with a $20 monthly limit to start with. A small Rust component beside the key proxy fetches the tokens (corrected 2026-12-23, ticket #49: CI's Python refresher was to be reused, but [ADR-0005](../adr/0005-rust-for-credential-path-components.md) asks for Rust on the credential path; CI keeps its own).
- **Own API key:** read once from the terminal without echo, stored only in the key proxy's Secret in the local cluster, and removed when switching back. It is documented as the less secure way.
- Subscription logins are not used: they are long-lived, and Anthropic does not allow a platform to collect or pass on other people's logins. A Team or Max plan's monthly API credits work with an API key; whether they also cover federated tokens is not known, also after the first runs ([plan credits](../real-claude.md#plan-credits)).
- This amends ADR-0006 and the rule in `AGENTS.md` that real secrets never live on the developer machine. The default setup still holds only dummies, and the check for real keys keeps guarding it.
- One fixed Claude model, set in the agent definition. Choosing models per run comes with the metrics spec.

### ADRs

New: the run interface as the boundary to the factory; the repository config; package fetch without executing code; the run log from model traffic and process starts. Amended: ADR-0006 (local Claude) and ADR-0012 (cache). In agent-microbox: toolchain bundles as signed copy-in; the process recorder.

## Testing Decisions

A good test checks what a caller of the run interface can observe: the patch, check results, events, stored outputs and refusals. It does not check pod manifests or internal calls unless they carry a security property.

### Seams

No new seam. The existing ones are extended:

1. **Runs through the run interface** (AMP seam 3, the highest). A small fixture repository per toolchain, and one that needs several, go in; the outcome is checked: patch, checks, log, factory state. With the scripted agent and the mock model this needs no real Claude. Most stories are proven here.
2. **`SandboxBackend`** (AMP seam 2). The contract suite gains: a large workspace, toolchains and packages present, a check box without model access, stopping one run. It runs against the fake, microVM and container backends.
3. **The Messages API hop** (AMP seam 1). The run log is compared with a known scripted conversation, streamed and not streamed; the pseudonymized form holds no planted personal data; the credential of either Claude mode never appears in a log, an event or a response.
4. **agent-microbox's own `run()` seam.** For toolchain bundles: a wrong signature or digest is refused before a box starts, the box shows no new mount, and the agent cannot change a toolchain. For the process recorder: a script that starts nested commands yields exactly those starts with the right parents.

### Security properties that need a test

- An agent that edits the repository config or the test command changes nothing about its own run.
- A package with an install script that calls out runs it only in the box, where the call is a denial event.
- A package whose hash does not match the lockfile ends the run.
- A manipulated cache entry is refused.
- An agent that prints false tool calls does not change the run log.
- An agent that tries to kill the process recorder, change its rules or read its key fails, and the attempt itself is recorded.
- A process record sent by the agent itself is refused.

### Layers and prior art

T1 with the fake backend and the mock model on every pull request; T2 on a KVM runner and with Docker; T3 with real Claude in the approval-gated evidence workflow. Prior art: the `SandboxBackend` contract suite, the scenario catalog, the conformance suite for the Messages API hop, and agent-microbox's L2 tests.

### Acceptance

With real Claude in a microVM, AMP solves a small, real ticket of its own repository. The result is a patch whose checks passed, its full run log with process starts, and its factory state, kept as evidence.

## Out of Scope

- The factory: choosing tasks, planning, scoring, benchmarks, self-improvement and the Open Factory Spec format.
- Metrics per model call and per run (tokens, cost, time to first token), and choosing the model per run: a separate platform spec.
- What counts as proof for each kind of task, for example a regression proof for a bug fix: a grilling session of its own, before the factory spec. Coverage rules likewise.
- Opening pull requests automatically and taking tasks from issues.
- A user interface, joining a running session, remote access and login.
- `devcontainer.json`, images brought by a repository, and packages that run scripts online.
- Toolchain bundles beyond Node, Python and Rust.

## Further Notes

### Order of work

1. Real Claude without a stored key, then with an own key.
2. The versioned run interface and the workspace hand-over.
3. Toolchain bundles in agent-microbox, then their use in AMP, and the cache.
4. Package fetch and checks.
5. The process recorder in agent-microbox; then run log, live events, stopping one run, factory state and retention.
6. Applying a patch to a local branch.
7. The proof on AMP's own repository.
8. Lite mode, last.

Agent-microbox tickets live in agent-microbox and block the AMP tickets that need them (ADR-0001).

### Facts to verify during implementation

- Whether Anthropic accepts the local cluster's identity with an uploaded key set, and what a newly created cluster needs.
- How long copying a Rust toolchain into a box takes. If one combination is used all the time, a ready-made image for it can be added later.
- Whether the audit subsystem works in the pinned runtime's kernel as its published configuration says, and how much it slows down a large build with many process starts.
- Whether a box's default CPU, memory and disk are enough to build AMP's own Rust workspace.
- AMP's PII tests need spaCy models, which no lockfile names. The ticket for the proof must avoid them or the models must be handled first.

### Known limits this spec accepts

- A green check does not prove that the change is covered.
- Code under test can always fake its own result; the second box only removes what the agent left behind.
- Patches that touch `.github/workflows/` are refused by agent-microbox (INV-32), so AMP cannot work on its own CI. That matches the rule that CI changes stay with the maintainer.
