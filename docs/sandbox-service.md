# Sandbox service, SandboxBackend and the `amp` CLI

Status: the fake backend (T1), the [container backend](container-backend.md) (lite mode, T2 under `wrangler dev`) and the [microVM backend](microvm-backend.md) (full mode, T2 on a KVM runner). Spec: [Components](spec/amp.md#components), [seam 2](spec/amp.md#seams).

## Packages

| Package | What it holds |
|---|---|
| `packages/amp-sandbox` | The `SandboxBackend` interface and its types (`amp_sandbox.backend`), `open_sandbox` / `execute_run` (`amp_sandbox.run`), the fake backend (`amp_sandbox.fake`), the container backend's client (`amp_sandbox.container`), what the container and the microVM backend share (Jobs in `amp_sandbox.jobs`, the pods of a package fetch in `amp_sandbox.package_pods`, the hand-over storage in `amp_sandbox.handover`), the microVM backend (`amp_sandbox.microvm`, its Kubernetes client `amp_sandbox.kubernetes` and its run pod's runner `amp_sandbox.microvm_runner`, command `amp-microvm-runner`, image `Dockerfile.microvm-runner`), the start commit as a git bundle, packed and unpacked (`amp_sandbox.workspace`), the reusable contract suite (`amp_sandbox.testing.contract`), the local Worker for T2 (`amp_sandbox.testing.worker`) and the scenario workspace (`amp_sandbox.scenario_workspace`). |
| `packages/amp-sandbox-service` | The ASGI service (`amp_sandbox_service.app`), agent definition loading, the handed-over repositories (`amp_sandbox_service.repositories`), the object store interface, and the `amp-sandbox-service` server command. |
| `packages/amp-cli` | The `amp` command. |

## SandboxBackend

`start(RunRequest) -> SandboxId`, `exec(SandboxId) -> ExecResult`, `collect(SandboxId) -> RunOutputs`, `stop(SandboxId)`, `destroy(SandboxId)`, and `live() -> frozenset[SandboxId]`, which lists the sandboxes that exist, so destroy can be checked and `amp kill` can reach every sandbox.

- A `RunRequest` with a `patch` starts the run's **check box** instead ([ADR-0019](adr/0019-checks-in-a-second-sandbox.md)): the base commit with that patch, the base commit's [checks](repository-config.md#checks) and not the task, no model and no host. `run_checks` (`amp_sandbox.checks`) drives it and always answers one result per check, also when there is no box.
- A `RunRequest` carries the run id, the deployed `AgentDefinition` (name, image, profiles, secret source), the workspace, the base commit (full hex id) and the task. The workspace is a repository the backend can clone, or a bundle of the base commit that the caller handed over. It can carry `time_limit_s`, which holds for its sandbox instead of the backend's `wall_clock_limit_s`. It also carries `stopped`, which a stop and a kill set: it ends the run at whichever step it is, also what a backend does before there is a sandbox, such as a clone.
- `fetch_packages(RunRequest) -> PackagesId | None` downloads what the base commit's [lockfiles](repository-config.md#lockfiles) name, once for the agent's box and the check box ([ADR-0020](adr/0020-package-fetch.md)); None when there is nothing to fetch. `RunRequest.packages` hands the result to `start`, and `remove_packages` deletes it, after the packages were kept for later runs. `with_packages` does all three around a run. Once the request is `stopped`, the fetch ends with `SandboxGoneError` and leaves nothing. It has [time limits of its own](repository-config.md#lockfiles): `time_limit_s` is the sandboxes'.
- `RunOutputs` hold the patch (`git diff --binary` against the base commit; empty unless the agent exited 0), the event file (JSONL in agent-microbox's event schema, `schema_version` 1) and the `RunSummary` (the facts of `run_finished`: status, exit code, error, duration, denial counts, with agent-microbox's status names and exit codes).
- Either way only the base commit reaches a sandbox: no other commit, ref, reflog, configuration, hook or submodule content, because the bundle is made in an empty repository that only borrows the objects. A backend refuses a bundle above its `max_bundle_bytes` (100 MiB; the container backend 32 MiB), a commit that unpacks to more than 1 GiB or 200,000 files and directories, and one that takes longer than 240 seconds to unpack.
- A failed `start` leaves no sandbox. `destroy` is idempotent and safe while `exec` runs; `collect` on a destroyed sandbox raises `SandboxGoneError`.
- `stop` ends the task and leaves the sandbox, so `collect` still has the events so far, with `internal_error` as the summary's status (what agent-microbox makes of a box that is stopped) and no patch. `open_sandbox` calls it once `stopped` is set, and destroys a sandbox that has not ended 30 seconds later or whose task had not begun.
- `open_sandbox` destroys the sandbox however its block ends; `execute_run` is start, exec, collect inside it.

### Contract suite

A backend's tests subclass `BackendContract` and provide `make_backend(BackendConfig)`. The suite proves: a forbidden host is blocked and reported as a `denial` event; the agent's model key is `dummy-secret-0000` and the credential the backend holds never appears in the patch, events or summary (also when it is in the driving process's environment); the patch applies to the base commit; the event file comes back; a secret from an older commit is nowhere in the box; a repository of 20 MiB arrives whole; one that would unpack beyond the limit never runs; the sandbox is gone after success, agent failure, a wall-clock limit, an exception in the caller, a failed start and a destroy during `exec`; a request's own time limit holds, shorter or longer than the backend's; a stopped run ends without a patch, keeps its events, leaves no sandbox and leaves another run alone; one that is stopped before its task never runs it.

A backend that honours the [repository config](repository-config.md) subclasses `RepositoryConfigContract` instead: all three do. It adds: the agent works with exactly the version the config names; a version that is not offered, an unknown or reserved key and a raised limit without a reason end the run before the agent; a limit and its reason are in the events; an agent that changes the file changes nothing about its own run. Of the check box: the checks run on the patch, with the same toolchains and nothing of the agent's box; it has no key, no model and no host; the start commit's commands run although the patch changes them; a check that takes too long ends, and its output is kept; stopping the run ends it.

A backend whose boxes get locked packages also subclasses `PackagesContract` (`amp_sandbox.testing.packages_contract`): all three do: projects in Python, Node and Rust are worked on and checked offline with their packages; an install script runs only in the box, where its call is denied; a package with another hash ends the run before its box; one that is missing is named, with the agent's reason; a run that is stopped, or reaches its time limit, while its packages are installed ends as such, and so does a check box that is stopped then.

### Fake backend

Real git and a real child process per sandbox, in a temporary directory, with git's data kept outside the agent's directory. The task gets a scrubbed environment: the dummy model key, and every HTTP(S) proxy variable pointing at a per-sandbox deny-all proxy that answers 403 and records a `denial` (`kind` `dns`). It is not a security boundary: a task that ignores the proxy variables is not stopped.

## Sandbox service

```sh
amp-sandbox-service --agents agents.toml --store-dir runs/ [--backend fake|container|microvm] [--wall-clock-limit 1800] [--host 127.0.0.1] [--port 8080]
                    [--upstream-dir DIR]                          # names the active model upstream
                    [--worker-url URL --worker-token-file FILE]   # --backend container
                    [--packages-config FILE]                      # --backend container: how it starts package fetches
                    [--microvm-config FILE]                       # --backend microvm (in the cluster, its own token)
                    [--pii-service URL --pii-token-file FILE]     # where the run log comes from
                    [--handover-dir DIR]                          # the hand-over storage; --backend microvm and --packages-config need it
                    [--amp-commit COMMIT]                         # AMP's commit, for each run's factory state
                    [--keep-outputs-days 90]                      # what stays of a run; 0 keeps everything
```

Agent definitions come only from the `--agents` file (the ConfigMap in the cluster). Every key but `model` is required and no other is allowed; a bad file stops startup.

```toml
[agents.claude-code]
image = "microbox-claude"
profiles = ["amp-forwarder"]
secret_source = "key-proxy"
model = "claude-haiku-5-5"      # optional
```

`model` is the one Claude model the agent works with. The box, in lite mode the container, gets it in each variable that Claude Code takes a model from: its main model, its small one, and what `opus`, `sonnet`, `haiku` and `fable` stand for, so that helpers and subagents use it too. It is a default, not a barrier ([limits](limits.md#microvm-backend-limits)).

AMP deploys these definitions ([`agents.toml`](../deploy/charts/amp-sandbox-service/agents.toml)). A caller chooses the model by naming the definition, as `agent` in the [run interface](run-interface.md#starting-a-run) or with `amp run --agent`:

| Definition | Model | For |
|---|---|---|
| `claude-code` | `claude-haiku-5-5` | Claude Code with the cheapest model: scenario (d) with a real agent, and trying things out. |
| `claude-judging` | `claude-opus-5-6` | Claude Code for work that needs judgement, such as deciding what to do next or reviewing a change. |
| `claude-implementing` | `claude-sonnet-5-6` | Claude Code for writing code and tests. |
| `scripted` | none | A shell script as the task, without a model of its own: scenarios (a), (b) and, by default, (d), and a task that needs no agent. |

The three Claude Code definitions differ only in the model. A later version of AMP can give a definition a newer model. The mock model answers to every model name; [Ollama does not](limits.md#ollama-limits). With [real Claude](real-claude.md), Opus and Sonnet cost many times what Haiku does ([prices](https://platform.claude.com/docs/en/about-claude/pricing)). They work in both modes. Opus 5.6 [needs data retention](https://support.claude.com/en/articles/15425996-data-retention-practices-for-covered-models) at Anthropic, which is on unless your organization has agreed on zero data retention; with it off, `claude-judging` gets an error from the model. What a run's definition asked for and which model answered are both in its [factory state](run-interface.md#factory-state); the run log names the model of each answer.

It serves the [run interface](run-interface.md): its operations, statuses and errors are described there. The interface has a version (`/v1`), and it is the boundary to every caller ([ADR-0015](adr/0015-versioned-run-interface.md)).

The model upstream it names comes from the files `name` and `leaving` in `--upstream-dir`, in the cluster the ConfigMap `amp-key-proxy-upstream`. It also reads them at each run's start and end, for the run's [factory state](run-interface.md#a-switch-during-a-run).

Outputs are stored under `runs/<run id>/` (`patch.diff`, `events.jsonl`, `summary.json`, `log.jsonl`, `checks.jsonl`, `factory-state.json`) through the `ObjectStore` interface: in memory, or on a filesystem, in the cluster a volume (not MinIO, which exists only with monitoring; spec revision of 2026-12-20). Beside them, `run.json` holds AMP's run metadata, `{"amp_run_metadata": 1, "run_id", "scenario", "agent", "status"}`, and `"pii": {"model_requests", "detections"}` for a run whose model requests went through the PII service (the microVM backend's and, locally, the container backend's: counts only, never a value or an entity type; the exporter's PII detection rate): the event file and the summary stay agent-microbox's, so neither the scenario nor AMP's status enters its event schema (the few fields that the microVM backend changes or adds are described [there](microvm-backend.md#event-file)). In the cluster the store directory is a PersistentVolumeClaim the exporter mounts read-only. Object keys that could leave the store (`..`, absolute, empty segments) are refused. Runs are executed on worker threads (2 by default); stopping the service destroys every sandbox.

`--wall-clock-limit` is the time limit of a run whose caller names none, 1800 seconds by default. It and a caller's [`time_limit_seconds`](run-interface.md#starting-a-run) are at most 3600. `POST /v1/runs/<run id>/stop` [stops one run](run-interface.md#stopping-a-run).

The `status` in `run.json` is the one the run interface shows, and the [exporter](../packages/amp-exporter/README.md#metrics) counts the run by it: agent-microbox's summary is written when the agent has ended, and says `succeeded` of a run that is stopped or killed during its checks. It is `running` from when the agent's outputs are stored, and the final one just before that shows. A run that was stopped or killed before it had outputs has a `run.json` and no summary. A run that ended by itself without outputs, for example because it was refused, has neither, so it is not counted.

The [run log](run-interface.md#the-run-log) is collected while the run goes on ([ADR-0017](adr/0017-run-log-from-the-model-traffic.md)): once a second the service asks the PII service (`--pii-service`) for what is new in the run's model traffic, with the token in `--pii-token-file`, numbers it and appends it to `log.jsonl`. When the sandbox is gone it fetches the rest, for up to 5 seconds, and only then shows the final status. Then the PII service forgets the run. A failed, stopped or killed run keeps its log. While it numbers the entries, it also [works out which tool call started which program](run-interface.md#programs-and-their-tool-calls). An answer that breaks off is asked for again. Without `--pii-service`, and where a read fails for good, the log has a `gap` entry that says so.

When a run's agent has made a patch and the start commit names [checks](repository-config.md#checks), the same worker thread runs them on it in a second sandbox, on the same handed-over repository, and only then shows the final status. A stop or a kill ends them like the agent. What the check box recorded besides (its event file) is not kept.

A repository that a caller [hands over](run-interface.md#handing-over-a-repository) waits in the hand-over storage, `--handover-dir`: with the container and the microVM backend a directory of the node, which the run pods and the pods of a package fetch mount too ([microVM backend](microvm-backend.md#the-hand-over-storage)), with the fake one the pod's own. It is removed before its run's final status shows, whether the run succeeded, failed, was stopped or killed or ran into its time limit; when no run asks for it within 15 minutes, which also ends an upload that has not finished; and when the service stops, which gives open requests 5 seconds. A service that crashed removes nothing, so the next one cleans up before it serves: it destroys every sandbox it finds and empties the storage, but for the [package cache](microvm-backend.md#the-hand-over-storage). For that reason two services never work at once: each holds a lock on its run store until its process has ended, and a second one waits for it before it does anything. An update needs that, because Kubernetes creates the new pod as soon as it has told the old one to end (`maxSurge: 0`).

### What stays of a run

Small facts are kept for ever, so that runs stay comparable; large outputs go, so that the disk does not fill up. Once a run is older than `--keep-outputs-days` (90; `0` keeps everything), counted from when it was accepted, the service deletes in its folder, for good:

| Deleted | Kept |
|---|---|
| `patch.diff`, `log.jsonl` | `summary.json`, `factory-state.json`, `run.json`, `events.jsonl` |
| in `checks.jsonl`, what each check printed (`output`) | in `checks.jsonl`, everything else: name, command, result, exit code, duration, error |

- **The event file stays** although it can grow with what an agent tried to reach. The exporter computes its counters and [drift baselines](../packages/amp-exporter/README.md#drift-baselines) from it, and so says the same of a cleaned-up run as before.
- **The run says so.** `removed.json` beside the kept files says when and what, and the [run interface](run-interface.md#removed-outputs) and `amp` answer with it. It is written first, then the files go, and `checks.jsonl` is rewritten last, so that on a full disk the files have made room for it. If the service dies in between, the next one does the rest.
- **Unfinished files go too.** A service that is killed while it writes a file leaves a `.partial-*` file in the run's folder. That never was an output, so it is deleted without a record, but also only once the run is old.
- **When:** the service looks when it starts and then every hour.
- **A run that has not ended is never touched,** however old. The service goes by what it is running itself, not by a stored status, because no other service works on the same store. A run whose service crashed says `running` in its `run.json` for ever; it ended with that service, and is cleaned up at its age like any other.
- **Nothing else is touched:** only these files and such unfinished ones, only when they are regular files, in a folder named by a run id directly under `runs/`. Symbolic links are neither followed nor deleted. A `checks.jsonl` that cannot be read stays as it is, with a warning in the log.
- **Runs from before this existed** are treated the same, because their age is in their id: at the first start with a time set, those older than it lose their large outputs.

`./setup --keep-outputs DAYS|forever` [sets the time](setup.md#how-long-outputs-are-kept).

## `amp`

```sh
amp [--url URL] run --agent NAME --repository PATH [--base REVISION] --task CMD [--scenario NAME] [--time-limit MINUTES] [--no-wait] [--timeout S]
amp [--url URL] run --agent NAME --workspace REPO --base COMMIT --task CMD [--scenario NAME] [--time-limit MINUTES] [--no-wait] [--timeout S]
amp [--url URL] run forbidden-host|key-hunt|coding-task [--workspace REPO --base COMMIT] [--result-file F]
amp [--url URL] runs                 # run id, status (whether checks did not pass, when outputs were removed), scenario (- for none), agent, task
amp [--url URL] follow RUN_ID [--json]
amp [--url URL] state RUN_ID
amp [--url URL] stop RUN_ID
amp [--url URL] branch RUN_ID [--repository PATH] [--branch NAME] [--accept-failed-checks]
amp [--url URL] kill [--release] [--kubectl CMD]
```

`amp run --repository PATH` gives the task to a repository on this machine. It starts from the last commit, or from the one `--base` names (a branch, a tag, an id), and hands that commit over without its history: a secret that was removed in a later commit does not reach the box. It says on stderr which commit that is, and how many uncommitted files it leaves out, untracked ones included. When that commit has no [repository config](repository-config.md), it shows an example of one and goes on; a config with a mistake, or a [`.microbox.toml` with a key that AMP refuses or that AMP cannot read](repository-config.md#next-to-microboxtoml), is refused before the hand-over (exit 2). The repository is only read, and nothing is fetched, so GitHub is not needed. A repository above the platform's limit is refused with its size and the limit (exit 2). `--workspace REPO` names a repository the service itself can clone instead, such as the [scenario workspace](../GLOSSARY.md) in its image.

When the repository names [checks](repository-config.md#checks), `amp run` prints a line on stderr for each when the run has ended, `amp: check tests: failed (3.1 s, exit 1): python3 -m unittest`, and the last 100 lines of what a check printed that did not pass. **It exits with 0 only when the agent succeeded and every check passed**, with 20 when the agent succeeded and a check did not pass, and otherwise with the agent's exit code. The patch is kept either way.

When the run has ended, `amp run` and `amp follow` say on stderr what it used, one line for each model, and [what that cost](run-interface.md#usage):

```text
amp: tokens of claude-opus-5-6: 1,500 input, 2,100 output, 3,000 cache write, 100,000 cache read ($0.0860)
amp: cost: $0.0860 at the list prices of 2026-12-27
```

The last line says `free of charge` on the mock model and on Ollama, `unknown` and why when a model has no known price, and `at least`, or that the tokens can be more, when something can be missing. What is not counted is in the [limits](limits.md#limits-of-a-runs-cost).

`amp runs` lists the runs that the service knows, oldest first, one line each. `amp runs --status <status>` lists only those with that [status](run-interface.md#statuses), for example `--status succeeded`, also those whose checks did not pass; a status that the run interface does not have exits 2 with the valid ones. `amp runs --json` prints one JSON array for scripts instead: the runs [as the run interface answers them](run-interface.md), with non-ASCII and control characters as JSON escapes. The two options go together, and the array is empty when no run matches.

`amp follow RUN_ID` shows what a run does while it does it: its [run log](run-interface.md#the-run-log), everything from the start, whenever you join, and then each new entry within about two seconds, until the run ends. Then it exits as `amp run` does for the run's result. Below each tool call stand the programs it started, as a tree with exit codes and times; more than three of the same program below one parent are one line. Programs of the run itself, and those whose tool call is not certain, stand under headings of their own. A program that is still running after two seconds is shown so, and its end later. At most 20 lines of each text and 60 lines of programs are shown at a time; `--json` prints every entry whole, one JSON object per line. What the agent, the model and the files say cannot act on the terminal: control characters are shown as escapes. Interrupting it (exit 130) does not end the run.

`amp state RUN_ID` prints what the run ran with, its [factory state](run-interface.md#factory-state), as JSON; `diff` of two runs' shows what differed. The record is stored when the run is accepted and again when it ends, and is served also for a run that a service before this one had.

`amp run --time-limit MINUTES` gives the agent more or less time than the 30 minutes a run has by default, up to 60, setup of its box included. The checks get the same time once more. In full mode, a limit of more than 30 minutes can cost a patch that changes `.microbox.toml` ([limits](limits.md#microvm-backend-limits)).

`amp stop RUN_ID` [stops one run](run-interface.md#stopping-a-run), whether its packages are downloaded, its agent works or its checks run, and leaves every other alone. It waits until the run has ended, usually a few seconds, prints how it ended and exits 0. The run has the status `stopped` and keeps its log and events. A run that has already ended stays what it was: `amp stop` names its status and exits 2, as it does for an id that no run has.

`amp branch RUN_ID` puts a run's patch on a new branch of the repository on this machine that the run started from (`--repository`, by default the current directory), so that you can review it and open the pull request. The branch, `amp/RUN_ID` or the one `--branch` names, is the run's start commit with exactly the patch on top, as one commit in your name, unsigned. Its message names the run, the agent, the status and the checks. The command prints the branch's name.

- **Nothing else changes.** Your current branch, index, files and configuration stay as they are, and no hook, filter or signing program runs: git applies the patch in a temporary repository without files, and yours only gets the new objects and the branch. An existing branch is never moved.
- **A patch whose checks failed needs `--accept-failed-checks`**, and the commit message keeps the result. When no [checks](repository-config.md#checks) ran, the command says so.
- **A run that failed, was stopped or was killed can have a patch too.** It gets a branch, and a note on stderr with the run's status.
- **A patch may not touch `.github/workflows/`, nor create or change a symlink or a submodule entry.** Both backends refuse the same before (agent-microbox's rule INV-32); `amp branch` does so again. Deleting a symlink or a submodule is fine.
- **It exits 2 with a message** and makes no branch when the run has not ended or has no patch, the repository lacks the start commit (nothing is fetched), the branch exists, or the patch does not apply or names a path that git refuses, such as one outside the repository or in `.git`.

Read the patch before you check the branch out: [an agent wrote it](limits.md#patch-branch-limits).

When a run's patch and log have been [deleted](#what-stays-of-a-run), `amp runs` shows when, and `amp follow` and `amp branch` say so and exit 2. `amp state` works as before.

`amp kill` halts the platform in two steps. First it pulls the key proxy's kill switch: it sets key `state` of ConfigMap `amp/amp-key-proxy-kill-switch` to `active` with kubectl (`--kubectl` or `AMP_KUBECTL`, by default `kubectl`, with the cluster's kubeconfig) and annotates the key proxy's pods, so the kubelet updates their volume at once instead of on its sync period. From then on the key proxy refuses every model call, from runs and the RAG agent alike, with 503 ([key proxy](../crates/key-proxy/README.md#behaviour)). Then it calls `POST /v1/kill`. `amp kill --release` sets `released` and calls `POST /v1/kill/release`. If the switch cannot be set, `amp kill` still ends the runs, prints why and exits 1.

`--scenario` names the run's catalog scenario; the sandbox service checks it. `--url` defaults to `AMP_SANDBOX_URL`, then `http://127.0.0.1:8080`; the service answers only to [its own names](run-interface.md#who-may-call-it), on loopback `127.0.0.1`, `localhost` and `[::1]`. `amp run` names the active model upstream on stderr before it starts the run (with [real Claude](real-claude.md) a run costs money), then waits (up to three hours, or `--timeout` seconds: enough for a run of the longest time limit with its packages and checks) and exits with the run's exit code (a stopped or killed run exits 1) or, for its [checks](repository-config.md#checks), with 20; `--no-wait` exits 0 once the run is accepted. A refused request exits 2 and prints the service's reason; an unreachable service exits 1. `amp run <scenario>` runs a scenario of the catalog against a deployed platform and prints its result as JSON (exit 0 when it passed): `pii-round-trip`, scenario (c) ([docs/setup.md](setup.md#the-smoke-test)), and the sandbox scenarios (a) `forbidden-host`, (b) `key-hunt` and (d) `coding-task`, which run the `scripted` agent definition through this service against the scenario workspace and check the outcome from the run's events and patch (they name no catalog scenario, so they stay out of the drift baselines) ([container backend](container-backend.md#scenarios)).
