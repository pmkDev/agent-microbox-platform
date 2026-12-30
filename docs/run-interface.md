# The run interface, version 1

Everything that starts or reads runs does it over this HTTP interface of the sandbox service: the [`amp` command](sandbox-service.md#amp), the scenarios, `./setup`'s smoke test and, later, the factory. It is the boundary between AMP and its callers ([ADR-0015](adr/0015-versioned-run-interface.md)): a caller builds on this page and on nothing else of AMP. Two parts of AMP do without it: the exporter reads the stored runs from their volume, and the [live demo](live-demo.md) on Cloudflare, where there is no sandbox service, has an API of its own.

The tables here are read by a test (`packages/amp-sandbox-service/tests/test_run_interface.py`), which asks the service for every operation, field, status and error in them and fails when one is missing here or answers differently. It also runs the `curl` examples.

## Reaching it

The service is cluster-internal: no pod may connect to it, and it has no address outside the cluster. It is reached from the machine that runs the cluster, through a port-forward to loopback:

```sh
KUBECONFIG=~/.local/state/amp/kubeconfig k3s kubectl port-forward --namespace amp svc/amp-sandbox-service 8080:8080
curl -s http://127.0.0.1:8080/v1/upstream
```

### Who may call it

There is no login: every program that reaches the port may start and end runs. A web page may not. A browser on the same machine reaches the port too, and a page open in it can send requests there. So the service refuses what only a browser sends for a page, or what only a browser can be tricked into, before it looks at anything else in the request:

| Header | Must be | Otherwise |
|---|---|---|
| `Origin` | absent | `from_web_page` |
| `Sec-Fetch-Site` | absent, or `none`: the user typed the address into the browser | `from_web_page` |
| `Host` | `127.0.0.1`, `localhost`, `[::1]` or, in the cluster, `amp-sandbox-service`, `amp-sandbox-service.amp`, `amp-sandbox-service.amp.svc`, `amp-sandbox-service.amp.svc.cluster.local`; each with any port or none | `unknown_host` |
| `Content-Type` | `application/json` on a `POST` that has a body, parameters allowed | `wrong_content_type` |

An HTTP client sends neither of the first two on its own, and the third comes from the address it is given. The rules are part of version 1 from the start. They keep web pages out, not programs: they are no login. Login and remote access are not part of the [spec](spec/repository-runs.md#two-layers-and-one-interface).

A page's WebSocket handshake is refused the same way, with `403` and `from_web_page`: no WebSocket library is installed, so the server reads the handshake as a plain `GET`. No operation takes a WebSocket.

## Version

Every path starts with the version, `/v1`. A path with another version, or with none, is refused with `unknown_version` and the versions the service speaks:

```json
{"error": "unknown interface version 'v2': this service speaks v1 (for example /v1/runs)", "code": "unknown_version", "versions": ["v1"]}
```

### What may change within version 1

These rules are a maintainer decision of 2026-12-24 ([ADR-0015](adr/0015-versioned-run-interface.md)). This list is the only one; the ADR refers to it.

Version 1 may grow without a new number:

- new operations, and new optional query parameters; without them an operation answers as before (today only [the run log](#the-run-log) has one, `from`; any other is ignored);
- new optional request fields, and a required request field that becomes optional; the run's field of the same name is then `null` when the request left it out;
- new values where this page lists some, for example an upstream or a scenario, and higher size limits;
- new fields in an answer, new outputs, new final statuses, new error codes;
- runs from before the service's last start in the list and by their id;
- an output that is removed some time after the run has ended;
- new event types in `events`, and new fields in its events and in `summary`, as long as their `schema_version` stays 1;
- new results of a [check](#checks), and new fields in the entries of `checks`, as long as their `schema_version` stays 1;
- new parts in the `state` of a [factory state](#factory-state), and new fields in its record, as long as its `schema_version` stays 1: a run from before has no such part, so compare the parts that both have;
- new entry types and sources in the [run log](#the-run-log), and new fields in its entries, as long as their `schema_version` stays 1;
- the wording of `error`.

So a caller

- ignores fields, event types and entry types it does not know, and expects values it does not know;
- treats every `status` but `running` as final: a run that has not ended is always `running`;
- goes by the HTTP status when it does not know an error's `code`.

Anything else that a caller could notice needs version 2: a field, a status or an operation that goes away or changes its meaning, a new required field, or another `schema_version` in `log`, `checks` or `factory_state`, or in `events` or `summary`, which agent-microbox raises only for a breaking change.

## Operations

| Operation | Does | Success | Answer | Errors |
|---|---|---|---|---|
| `POST /v1/repositories` | [Announces a repository](#handing-over-a-repository) to hand over. | 201 | `repository_id` | `invalid_json`, `body_too_large`, `invalid_request`, `repository_too_large` |
| `PUT /v1/repositories/<repository id>` | [Hands it over](#handing-over-a-repository). | 200 | `repository_id`, `base_commit` | `unknown_repository`, `repository_too_large`, `invalid_repository` |
| `POST /v1/runs` | [Starts a run](#starting-a-run). | 202 | `run_id`, `status` | `invalid_json`, `body_too_large`, `invalid_request`, `unknown_repository`, `platform_killed` |
| `GET /v1/runs` | Lists the runs the service knows, oldest first. | 200 | An array of [runs](#a-run) | none |
| `GET /v1/runs/<run id>` | Reads one run. | 200 | A [run](#a-run) | `unknown_run` |
| `GET /v1/runs/<run id>/log` | Reads the [run log](#the-run-log), also while the run goes on. | 200 | The [entries](#the-run-log) | `unknown_run`, `invalid_request`, `output_removed` |
| `GET /v1/runs/<run id>/outputs/<output>` | Fetches an output of a run. | 200 | The [output](#outputs) itself | `unknown_run`, `unknown_output`, `output_removed` |
| `POST /v1/runs/<run id>/stop` | [Stops](#stopping-a-run) one running run and leaves every other alone. | 202 | `run_id`, `status` | `unknown_run`, `run_ended` |
| `GET /v1/upstream` | Names the model upstream, to show before a run starts: with real Claude a run costs money. | 200 | `name`, `leaving` | none |
| `POST /v1/kill` | Ends every running run, destroys every sandbox and starts no new run until the release. | 200 | `killed_runs`, `destroyed_sandboxes` | none |
| `POST /v1/kill/release` | Lets runs start again. | 200 | `released` | none |

- **Starting:** the accepted run's `status` is always `running`.
- **Known runs:** today the service forgets its runs when it restarts, so it knows those since its last start. Only a run's [factory state](#factory-state) is still answered, and that its [large outputs were removed](#removed-outputs).
- **Upstream:** `name` is `mock`, `ollama` or `anthropic`, and `null` when the service cannot tell. `leaving` is `anthropic` while a switch back from real Claude is not complete, so real Claude may still answer and cost money; otherwise `null`.
- **Kill:** `killed_runs` holds the ids of the ended runs, `destroyed_sandboxes` is a number, `released` is always `true`. The killed state is the service's memory: a restart of its pod releases it (the key proxy's [switch](sandbox-service.md#amp) stays).

The errors that any path can answer are in the [table of errors](#errors).

## Handing over a repository

A run can work on a repository that only the caller has. The caller packs one commit, the run's start commit, as a git bundle, and hands it over in two requests; the service never fetches it, so it needs no access to where the repository came from. `amp run --repository` does all of this ([sandbox service](sandbox-service.md#amp)).

1. `POST /v1/repositories` with `{"size_bytes": <the bundle's size>}`. Above the platform's limit it is refused with the size and the limit: 100 MiB in full mode, 32 MiB in lite mode.
2. `PUT /v1/repositories/<repository id>` with the bundle as the body, of exactly that size. The service counts what it reads and stops where it exceeds the announced size, whatever length the request declares. The answer names the commit the bundle holds.

Then a run names the `repository_id`. What holds for it:

- **One commit.** The bundle holds the start commit as its only ref, `refs/amp/base`, and needs no other commit: `# v2 git bundle` or `# v3 git bundle`. `git clone --depth 1 --no-checkout file://<repository> start`, then in it `git update-ref refs/amp/base HEAD` and `git bundle create start.bundle refs/amp/base`, make one. The caller decides what is in it: a bundle packed with older history brings that history into the box. (Of a `workspace_repository` the service packs the start commit itself, always without its history.)
- **One run.** The first run that names it gets it. A second one is refused with `unknown_repository`.
- **It goes with its run**, before the run's final status shows, and 15 minutes after its announcement when no run has named it; an upload that is still going on then is refused with `unknown_repository`. A restart of the service removes all of them.
- **Its id is its only name.** It can be named once the upload is complete and its header checked. A `workspace_repository` that leads to where the service keeps what was handed over is refused with `invalid_request`, however it is spelled.
- **It is untrusted.** The service never runs git on it: its content is read only where the run's box is made. A commit with paths that lead out of the workspace ends the run as `internal_error` before its agent starts, and so does one that is [too large unpacked](#starting-a-run).

```sh
curl -s http://127.0.0.1:8080/v1/repositories -H 'Content-Type: application/json' -d '{"size_bytes": 48211}'
```

## Starting a run

The body is a JSON object of at most 256 KiB with these fields; exactly one of `workspace_repository` and `repository_id` says what the run works on, and `null` for the other is the same as leaving it out. Each but `time_limit_seconds` is a non-empty string of at most 64 KiB. Any other field is refused: an agent's image, profiles and secret source come only from deployed configuration, never from a caller.

| Field | Required | Meaning |
|---|---|---|
| `agent` | yes | The name of a deployed agent definition, and with it the model the agent works with ([which there are](sandbox-service.md#sandbox-service)). |
| `workspace_repository` | one of the two | The repository the run works on, as a URL (`https`, `http`, `ssh`, `git` or `file`) or an absolute path that the service can clone: a git repository, not a bundle, and [not one that was handed over](#handing-over-a-repository). A path has at most 4,096 bytes. An installed AMP reaches no repository on another machine, whatever the URL: its NetworkPolicy lets the service speak only to its backend. There this is a path in the service's own container, such as the [scenario workspace](../GLOSSARY.md)'s; hand over any other repository. |
| `repository_id` | one of the two | The repository the run works on, as one the caller [handed over](#handing-over-a-repository). |
| `base_commit` | yes | The commit the run starts from: its full lower-case hex id, not a branch. Of a handed-over repository, the commit that was handed over. |
| `task` | yes | What the agent does. |
| `scenario` | no | The [catalog scenario](../GLOSSARY.md) the run belongs to, whose [drift baseline](setup.md#monitoring) it joins: `forbidden-host`, `key-hunt`, `pii-round-trip` or `coding-task`. `null` is the same as leaving it out. |
| `time_limit_seconds` | no | How long the agent may take: a whole number from 1 to 3600 (60 minutes), more is refused. Installing the packages of its [lockfiles](repository-config.md#lockfiles) in its box counts, downloading them before does not. The [checks](#checks) get the same time once more. `null` is the same as leaving it out: then it is the platform's limit, 30 minutes unless its operator set another one. |

```sh
curl -s http://127.0.0.1:8080/v1/runs -H 'Content-Type: application/json' -d '{
  "agent": "scripted", "workspace_repository": "/opt/amp/scenario-workspace",
  "base_commit": "30e65ce43cc44d196627f55174470980fe94634f", "task": "echo hello > hello.txt"}'
```

Either way the box gets the start commit without its history, and a commit that unpacks to more than 1 GiB or 200,000 files and directories, or takes longer than 240 seconds to unpack, ends the run as `internal_error` before its agent starts. So does a `workspace_repository` that the service cannot fetch and pack within 240 seconds. A stop or a kill ends that at once.

The example runs against the [scenario workspace](../GLOSSARY.md), at its pinned commit.

## A run

| Field | Meaning |
|---|---|
| `run_id` | `YYYYMMDDTHHMMSSZ-<16 hex>`, the UTC second it was accepted and 64 random bits. |
| `agent` | As in the request. |
| `workspace_repository` | As in the request, `null` when the run works on a handed-over repository. |
| `repository_id` | As in the request, `null` when it named none. The repository itself is gone when the run has ended. |
| `base_commit` | As in the request. |
| `task` | As in the request. |
| `scenario` | As in the request, `null` when it named none. |
| `time_limit_seconds` | As in the request, `null` when it left the platform's limit in force. |
| `status` | One of the [statuses](#statuses). |
| `exit_code` | The status as agent-microbox's exit code, `null` while the run is `running`. |
| `error` | Why the run did not succeed, a sentence for people; `null` when there is nothing to say. |
| `checks` | What the repository's own [checks](#checks) came to, in the order of the repository config. An empty array until they have ended, which is shortly before the run's `status` changes, and when none ran. |
| `usage` | The tokens the run used, per model, and [what they cost](#usage); `null` while the run is `running`. Of every run that has ended, also one that failed, was stopped or was killed: what it had used until then. |
| `outputs` | For each of `patch`, `events`, `summary`, `log`, `checks`, `factory_state` and `metadata`, `null` when the run has not kept it (yet), otherwise where AMP stores it. That place is AMP's own: a caller only asks whether it is `null` and fetches the [output](#outputs) by its name. `patch` and `log` are `null` again once they are [removed](#removed-outputs). |
| `outputs_removed_at` | When the run's large outputs were [removed](#removed-outputs), in UTC; `null` while it has them all. |

### Statuses

`running` is the only status of a run that has not ended. Except `running`, `stopped` and `killed`, they are agent-microbox's own, with its exit codes.

| Status | Exit code | Meaning |
|---|---|---|
| `running` | `null` | Accepted, and not over yet: its [packages](repository-config.md#lockfiles) are downloaded, the agent works, or the [checks](#checks) run on its patch. |
| `succeeded` | 0 | The agent ended with 0. Whether its patch is any good is in [`checks`](#checks). |
| `internal_error` | 1 | The platform failed, not the agent: `error` says where. |
| `policy_rejected` | 4 | The run's rules were refused, no box started: the [repository config](repository-config.md) or the repository's [`.microbox.toml`](repository-config.md#next-to-microboxtoml), by AMP, or agent-microbox's own policy. `error` names the key. |
| `limit_reached` | 5 | The run reached a limit, for example its time. |
| `patch_rejected` | 6 | The agent ended, but its patch was refused: because it changes a workflow or a `.git`, leaves a symlink or a submodule, names an unsafe path, holds what git does not write, or is larger than allowed, by default 1 MiB (agent-microbox's rules, which lite mode applies too), or because it does not apply to the start commit ([limits](limits.md#microvm-backend-limits)). `error` says why. |
| `agent_failed` | 7 | The agent ended with another code than 0. |
| `hook_blocked` | 8 | A hook of one of the agent definition's profiles stopped the run before its box started. A repository has no hooks. |
| `image_rejected` | 9 | The agent image failed its signature or digest check, or cosign did not finish it; no box started. |
| `login_state_found` | 10 | An agent's login state was in the workspace, the image or the prepared packages; the agent did not run. |
| `toolchain_rejected` | 11 | A toolchain the repository config names is not offered in that version (`error` lists what is), its signature or digest was wrong, or it could not be downloaded; no box started. |
| `packages_rejected` | 12 | A package that the [lockfiles](repository-config.md#lockfiles) name cannot be downloaded, has another hash or cannot be installed, or the agent needs one that they do not name. `error` names the package and the reason. |
| `stopped` | 1 | Ended by `POST /v1/runs/<run id>/stop` (`amp stop`). |
| `killed` | 1 | Ended by `POST /v1/kill` (`amp kill`). |

### Stopping a run

`POST /v1/runs/<run id>/stop` ends one run, whether its [packages](repository-config.md#lockfiles) are downloaded, its agent works or its [checks](#checks) run, and needs no body. Other runs go on, and new ones can start.

- **It answers at once, the run ends a little later.** The run stays `running` until its sandbox is gone, usually within seconds, and has the status `stopped` then. A caller waits for that as for any other end. A run that still waited for its turn is `stopped` in the answer already.
- **It keeps what it had:** its `log`, and the `events` of the sandbox that ran, when it had one. One that is stopped while its packages are downloaded has had none. (A sandbox that does not end by itself within 30 seconds is destroyed, and its events with it.) There is no `patch` of an agent that was stopped; one that was stopped during its checks has it. In full mode the denials of a stopped sandbox are not among the events ([limits](limits.md#microvm-backend-limits)).
- **Again** is no error while the run ends. Once it has ended, however it did, the answer is `run_ended`, whose `error` names the status, and the run stays what it was.
- **`error`** says more than that it was stopped when something went wrong besides, for example a sandbox that could not be destroyed.
- **A run that was both stopped and killed** is `killed`.

### Checks

The start commit's [repository config](repository-config.md#checks) can name checks. When the agent has succeeded with a patch, the platform runs them on it in a second box, one after the other, and the run ends after them. `status` stays what the agent's work came to, so a run can have `succeeded` with a check that `failed`. The patch is good to use when every check in `checks` has `passed`.

| Field | Meaning |
|---|---|
| `name` | Its name in the repository config. |
| `command` | The command that ran, as the start commit has it. |
| `result` | One of the [results](#results). |
| `exit_code` | The command's exit code, `null` when it did not end by itself. |
| `duration_ms` | How long it ran, by the clock of the check box: whole seconds where its `date` knows no `%N`, and too short, at least 0, if that clock was set back meanwhile. |
| `error` | Why it has no exit code, a sentence for people; otherwise `null`. |

What a check printed is in the [output](#outputs) `checks`.

#### Results

| Result | Meaning |
|---|---|
| `passed` | The command ended with 0. |
| `failed` | The command ended with another code. |
| `timed_out` | The time for the checks was used up before it ended, or before it began, by the checks before it or by the installation of the [packages](repository-config.md#lockfiles). |
| `error` | The platform could not run it, or did not get its result. |

Only `passed` speaks for the patch; a caller treats a value it does not know like `failed`.

### Usage

What the run used comes from the model's answers, which the PII service reads on their way to the agent; nothing the agent says changes it. Each [model call](#the-run-log) is priced by itself, at Anthropic's list prices.

| In `usage` | Meaning |
|---|---|
| `models` | One entry for each model that answered, sorted by name: `model`, `input_tokens`, `output_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `cache_read_tokens` and `cost_usd`. Empty when the run made no model call. |
| `cost_usd` | What the run cost, in US dollars: the sum over `models`. `null` when that is not known, never 0 in its place. |
| `free_of_charge` | `true` when the run's model upstream charges nothing (`mock` or `ollama`): then every `cost_usd` is 0. `false` with real Claude (`anthropic`). `null` when it is not known, for the reasons for which [`model_upstream`](#a-switch-during-a-run) is not: then the cost of every model is `null` too. |
| `prices_of` | The day of the prices, for example `2026-12-27`. |
| `incomplete` | `null` when every answer of the model is counted; [what the answers do not say](limits.md#limits-of-a-runs-cost) is missing all the same. Otherwise why something can be missing, a sentence for people: then the run used at least these tokens, and `cost_usd`, if it is not `null`, is the least it cost. |

- **`model`** is the name the answers carried, and `null` for answers that named none. The mock model answers with the name it was asked for, so only `free_of_charge` tells it apart.
- **The four kinds of prompt tokens do not overlap:** `input_tokens` are those that were neither read from the prompt cache (`cache_read_tokens`) nor written to it (`cache_write_tokens`). `cache_write_1h_tokens` are the part of `cache_write_tokens` that was written for one hour, which costs more than for five minutes; a write whose time the answer does not say counts among them.
- **A model without a known price** has its tokens and `null` as `cost_usd`, and then the run's `cost_usd` is `null` too. The prices are in one table, [`amp_common/prices.py`](../packages/amp-common/src/amp_common/prices.py), with their date and source.
- **Not counted** is what the answers do not say or the table does not have, such as fees for server-side tools; [the list](limits.md#limits-of-a-runs-cost) is in the limits. It is an estimate, not Anthropic's bill.

### Outputs

Stored when the run has ended; `patch`, `events` and `summary` are there as soon as the agent has, before its [checks](#checks) run. An output the run does not have is `null` in the run and answers `unknown_output`. Whether a run succeeded is in its `status`, not in what it kept: a run that changed nothing succeeds without a patch, and one that was stopped or killed late may have a patch.

| Output | Content type | Content |
|---|---|---|
| `patch` | `text/x-diff` | `git diff --binary` against the base commit. Not there when nothing changed or none was collected. `amp branch` puts it on a new local branch ([sandbox service](sandbox-service.md#amp)). |
| `events` | `application/jsonl` | The event file, in agent-microbox's [event schema](https://github.com/pmkDev/agent-microbox/blob/main/docs/configuration.md#events), `schema_version` 1. |
| `summary` | `application/json` | The run summary, the facts of agent-microbox's `run_finished` event, `schema_version` 1. |
| `log` | `application/jsonl` | The whole [run log](#the-run-log), `schema_version` 1. Of every run that got as far as its sandbox, also of one that failed, was stopped or was killed. |
| `factory_state` | `application/json` | What the run ran with: its [factory state](#factory-state), `schema_version` 1. Of every run, from the moment it is accepted, and also after a restart of the service. |
| `checks` | `application/jsonl` | One entry for each of the run's [checks](#checks), with the fields it has there and `schema_version` (1), `run_id`, `output` (what the command printed on stdout and stderr, as text: its end, when it is long) and `omitted_bytes` (how much is missing before that). Only when checks ran. What they printed can be [removed](#removed-outputs) later: then `output` is empty, `omitted_bytes` counts all of it, and `output_removed_at` says when. |

`metadata` is AMP's own record for the exporter and is not served; what a caller needs of it is in the run.

### Removed outputs

The platform deletes the large outputs of a run 90 days after it was accepted, or after the time its [operator set](setup.md#how-long-outputs-are-kept): the `patch`, the `log` and what the [checks](#checks) printed. That is final. It never happens to a run that has not ended, and everything else stays: the run's `status` and `checks`, and the outputs `events`, `summary`, `factory_state` and `checks`, the last without what was printed.

- **The run says so:** `outputs_removed_at` is the time, and `patch` and `log` are `null` in `outputs`. A run that had nothing to remove has no such time.
- **Asking for one of them** is refused with `output_removed`, whose third field `removed_at` is the time, as is reading the log with `GET /v1/runs/<run id>/log`. An output that the run never had is `unknown_output`, as before.
- **After a restart of the service,** which forgets its runs, both still answer `output_removed`. Of such a run, `GET /v1/runs/<run id>` answers `unknown_run`, whose `error` names the time.

A caller that needs a patch or a log for longer fetches it before.

## Factory state

The factory state is what determined how a run behaved, so that two runs can be compared. `GET /v1/runs/<run id>/outputs/factory_state` answers it, and `amp state <run id>` prints it, for every run: also one that was refused, failed, ran into its time limit, was stopped or was killed. It is kept over a restart of the service, which forgets the run itself.

| Field | Meaning |
|---|---|
| `schema_version` | 1. |
| `run_id` | The run's: the one fact of this run alone. |
| `state` | What the run ran with. Two runs with the same setup have the same `state`, and a change to one part of the setup changes that part of it. |

Each part of `state` is an object with `value`. Where the value was not observed, `value` is `null` and `unknown` says why. A configured value never stands in for one that was not observed, and no reason names anything of the single run.

### What `state` holds

| In `state` | `value` | Where it comes from |
|---|---|---|
| `amp_commit` | The commit of AMP's configuration. | `./setup` names the commit of the checkout it builds and installs AMP from. Unknown when that checkout had uncommitted changes to what is installed, or AMP was installed otherwise. |
| `microbox_version` | The version of agent-microbox. | What the binary that ran the run says of itself. |
| `agent_image` | The image of the box, by digest. | The image agent-microbox verified for the run and boots its box from. |
| `toolchains` | A list of `name`, `version` and `bundle` (by digest), sorted; empty when the run had none. | The bundles agent-microbox verified and copied into the box. |
| `models` | The names of the models that answered, sorted; empty when the run had its turn and none did. An answer without any content leaves no entry in the log, so its model is missing here. | The [answers](#the-run-log) in the run's model traffic. Unknown when that was not recorded completely. It is the name the answers carried, not proof of who answered: the mock model answers with the name it was asked for, which the agent chooses. `model_upstream` tells the two apart. |
| `model_upstream` | The name of the key proxy's upstream, as in `GET /v1/upstream`: `mock`, `ollama` or `anthropic`. Known also when the run had its turn and made no model call. | The platform's own configuration, which no agent reaches, read at the run's start and end. Unknown when the files say at either moment that a switch is not complete, or when [one was seen in between](#a-switch-during-a-run). |
| `agent_definition` | `name`, `image`, `profiles`, `secret_source` and `model`. | The deployed definition the run was given. Its `image` and `model` are what was asked for: what was used is in `agent_image` and `models`. |
| `skills` | Always unknown for now. | AMP gives an agent no skills of its own, and does not see which ones it loads. A repository's skills are part of the start commit, an image's of the agent image. |
| `start_commit` | The commit the box's workspace started from. | The commit that was checked out for the box. |

In lite mode there is no microbox and nothing shows which image a container runs, so `microbox_version` and `agent_image` are unknown, and so is `toolchains` when the run asked for some: nothing checks them for the single run. A run whose box did not report has unknown values for what only the box knows: one that was killed while its agent worked, one that was stopped and whose events were lost, or one that was killed or stopped before it had a box. A run that is stopped while its agent works otherwise keeps what its box had reported by then, and one that ends during its checks has all values of the agent's box. One that ends with `packages_rejected` has them too when a package was missing or could not be installed in its box, and at most its `microbox_version` when its packages were refused before there was one. A run that is stopped before its turn has nothing of all this, also no `models` and no `model_upstream`: each says that the run ended before a box was started. What the caller asked of the single run, its task and its time limit, is not part of the state. The check box of a run is not part of its factory state: it gets the same image and toolchains from the same release.

### A switch during a run

`model_upstream` is known only if the files that name the upstream were not written anew between the run's start and its end, so a switch away and back makes it unknown too. Some switches can stay unnoticed, because the service has only these files, which the cluster renews up to about a minute after a change:

- one that has not reached the files when the run ends, or that went there and back before they were renewed;
- one that is still going on when the run starts and has no mark that says so. `deploy/upstream.sh` marks a switch back to the mock model and one with `claude-key`, but not one with `claude`, and `./setup --upstream mock` or `ollama` marks none. Until such a switch has ended, the key proxy's old pod may still answer, although the files name the new upstream.

A mark that a failed switch left behind makes `model_upstream` unknown for every run until a switch is complete.

So switch while no run is going on, and start runs once `deploy/upstream.sh` or `./setup` has ended.

## The run log

The run log is the ordered record of what happened in a run, for people who follow it and for programs. The platform writes it from two sources: the traffic between the agent and the model, which passes the [PII service](../packages/amp-pii-service/README.md) in every mode, and, in full mode, the reports of agent-microbox's process recorder, which runs as root in the box and sees every program that starts there. The agent cannot write to it, so what an agent prints is not in it. [ADR-0017](adr/0017-run-log-from-the-model-traffic.md) has the reasons and the limits.

`GET /v1/runs/<run id>/log` answers the entries from the start, and `?from=<sequence>` those from this sequence number on, as JSON lines. Only a line feed ends a line: U+2028 and its like, which some languages also take for a line break, can stand in an entry as they are. An answer can end before the log does: it holds about 4 MiB at most, but at least one entry if there is one. To follow a run from any moment on:

1. Read the run's `status`.
2. Read the log from the sequence number after the last one you have, until an answer is empty.
3. If the `status` of step 1 was `running`, wait a second and start again. Otherwise you have the whole log.

`amp follow <run id>` does this ([sandbox service](sandbox-service.md#amp)). The log is complete before the final status shows; from then on it is also the output `log`.

### Entries

Every entry has `schema_version` (1), `run_id`, `sequence` (1, 2, 3 and so on, without a gap in the numbers), `ts` (when the platform saw it, in UTC) and `type`. All but `process_start`, `process_exit` and `gap` have `model_call`, the number of the model call it belongs to: an agent can make several at once, and then their entries mix.

| Type | Its own fields | Meaning |
|---|---|---|
| `system_prompt` | `text`, `omitted` | Instructions the agent gave the model. |
| `user_message` | `text`, `omitted` | What the agent told the model as the user: the task, and whatever else is not a tool's result. |
| `model_message` | `text`, `complete`, `model` | What the model said. |
| `model_thinking` | `text`, `complete`, `model` | What the model thought, where the API shows it. |
| `tool_call` | `tool_call_id`, `tool`, `input`, `complete`, `model` | A tool call the model asked for: the tool's name, and its input as JSON. Whether and how the agent carried it out is not known here. |
| `tool_result` | `tool_call_id`, `text`, `is_error`, `omitted` | What the agent told the model the tool call gave. |
| `altered_history` | `text` | Something the agent told the model it had said, and of which the platform has no record: a block of the Messages API, as JSON. |
| `model_error` | `status`, `text` | A model call that got an error instead of an answer: the HTTP status and the message. The status is 200 when an answer broke off. |
| `usage` | `model`, `input_tokens`, `output_tokens`, `cache_write_tokens`, `cache_write_1h_tokens`, `cache_read_tokens`, `complete` | What a model call used, at its end, [as the model reported it](#usage). A call whose answer was lost, broke off or did not fit into the log has one too, besides its `model_error`. There is none for a call that was refused or for which the model path answered an error status. |
| `process_start` | `process`, `parent`, `replaced`, `exe`, `argv`, `argv_truncated`, `started_at`, `tool_call_id`, `uncertain`, `uncertain_because` | A [program that started in the box](#programs-and-their-tool-calls). |
| `process_exit` | `process`, `exit_code`, `signal`, `ended_at` | The end of its process: `exit_code`, or the `signal` that ended it. Both are `null` when the kernel did not say how, in practice after a kill. |
| `gap` | `source`, `text` | Entries are missing here, or can be, and why; at the end of the log, also from an earlier model call that did not end. `source` says of what: `model_traffic` or `process_starts`. |

- **`model`** is the name of the model that answered, as its answer gives it; it is left out when the answer named none.
- **Text is whole.** Nothing is cut. A block of a kind that has no text is in `text` as its JSON; an image or another document that is not text is not in the log, and `omitted` names its kind.
- **`complete`** is `false` when the agent got only a part, because the answer broke off or the agent hung up. The `input` of a tool call is then a string: the JSON as far as it came. An event of a streamed answer that cannot be read is a `model_message` of its own, as it came, and a block it falls into is not complete either. Of a `usage`, it is `false` when the answer did not come to its end or did not report its tokens: the call can have used more.
- **Each thing once.** An agent sends the whole conversation with every model call. The log has only what is new in it, and a request that is sent again unchanged adds nothing.
- **No credentials.** The headers of a model call are not in the log, and anything in an entry that is shaped like an Anthropic key is `[REDACTED]`. Another secret that the agent reads and tells the model is in it, as in the model's view.
- **Personal data is in it as the agent saw it.** The log stays on your machine. What goes to Langfuse is the form the model saw, with pseudonyms.
- **Not in it:** the definitions of the tools, requests to count tokens, and requests the PII service refuses before it reads them (over its rate limit, larger than 32 MiB, more than 64 MiB open at once, or when the log is full already).

### Programs and their tool calls

Every program that starts in a full mode box is an entry of its own, also those that a script or a tool starts, and the platform's own around the agent. Nothing is grouped or left out in the log; `amp follow` groups what it shows.

- `process` is the number of the start in its run, and what `parent` and `process_exit` refer to. Numbers grow, with gaps.
- `parent` is the start of the program that started this one: `0` when that was the recorder itself, and `null` when the kernel's report of it is missing. `replaced` is `true` when the program took over its parent's process with `exec`; the parent then has no `process_exit` of its own.
- `exe` is the program's file, for a script its interpreter. `argv` is the command line, cut at 128 KiB if `argv_truncated`. **The agent can falsify `argv`**, and a true command line does not say what the program did ([limits](limits.md#run-log-limits)).
- `started_at` and `ended_at` are the box's clock. `ts`, as everywhere, is when the platform saw the entry, some tenths of a second later: the end of a tool call's last program normally stands after the `tool_result`.
- `tool_call_id` names the tool call the program belongs to, `null` when there is none. `uncertain` is `true` when that cannot be told, and then `tool_call_id` is `null`: AMP does not guess. `uncertain_because` says why, and is `null` when `uncertain` is `false`.

A program belongs to a tool call

1. when the program that started it does, however late it starts;
2. or when the agent itself started it while exactly one tool call was open: from the `tool_call` to its `tool_result`. The agent is the one program that can have asked the model: the only one that ran at the `tool_call`, whether another would be above it, below it or left over from an earlier tool call. Not counted are the programs that belong to this tool call (one that starts at once can seem to run before it), the platform's own programs and the shell in which the platform starts the task (`/bin/sh -c <task>`), until a program takes its place. That shell cannot ask by itself: the model answers over TLS, for which a shell needs a program, and that program counts.

The first program of the agent belongs to no tool call, also when it is reported only after one: somebody must have asked the model before, and no program that could was there. After a `gap` nobody can say which one was the first, so it is `uncertain` (`entries_missing`).

A program is `uncertain` for one of these reasons. What it starts has the same one.

| `uncertain_because` | When |
|---|---|
| `several_tool_calls` | Two or more tool calls were open when it started. Each counts as open from 5 ms before its `tool_call`, because AMP allows for that much difference between the clocks. |
| `other_program` | More than one program can have asked (such as an agent with an MCP server or another helper running, or one started by a script of its own or by `npx`), or another one asked than the one that started it (such as a shell script that calls the model with `curl` and then acts on the answer itself). |
| `near_tool_call` | It started within a second before or after a tool call. The box's clock can be some milliseconds behind the platform's, so a program that a tool call starts at once can seem to start before it ([limits](limits.md#run-log-limits)). |
| `clocks_differ` | The box's clock and the platform's differ, for example because the machine's own clock [jumps](limits.md#run-log-limits), or no report has arrived within a second yet, so that nobody can tell. |
| `entries_missing` | A `gap` stands before it, the time of an entry could not be read, or more than 100 tool calls were open. |
| `reported_late` | It was reported more than a minute after the tool calls of its time. |
| `unknown_parent` | The program that started it is not known. |

The recording is complete when the log has no `gap` with the source `process_starts`. Lite mode has no process recorder: there the log ends with one that says so, and so does the log of a run that ended before its box started, or whose box was destroyed: because it was [stopped](#stopping-a-run) or killed, or had reached its time limit.

## Errors

Every refusal is a JSON object with `error`, a sentence for people, and `code`, which does not change within a version. Two have a third field: `unknown_version` has `versions`, and `output_removed` has `removed_at`.

| Code | HTTP status | When |
|---|---|---|
| `from_web_page` | 403 | Any path, when the request [comes from a web page](#who-may-call-it). |
| `unknown_host` | 403 | Any path, when the request names a [host](#who-may-call-it) that is not the service. |
| `wrong_content_type` | 415 | Any path, when the body of a `POST` is not marked as `application/json`. |
| `unknown_version` | 404 | Any path that does not start with a version the service speaks. |
| `unknown_operation` | 404 | Any path of the version that is none of the operations above. |
| `method_not_allowed` | 405 | The path is an operation's, but not with this method; the header `Allow` names those it has. |
| `service_error` | 500 | A fault in the service, for any operation; its log has the details. |
| `invalid_json` | 400 | The body is not JSON. |
| `body_too_large` | 413 | The body is larger than 256 KiB. |
| `invalid_request` | 422 | A field is missing, unknown, or has a value that is not allowed, `from` of the run log included; no run was started. |
| `repository_too_large` | 413 | The announced repository is above the platform's limit, or the upload is larger than announced. |
| `invalid_repository` | 422 | The upload is not a git bundle of one start commit, or shorter than announced. It is not kept; a new try starts with a new announcement. |
| `unknown_repository` | 404 | No handed-over repository with this id is waiting: it was never announced or uploaded, has its run already, or has expired. |
| `platform_killed` | 503 | The platform is killed; runs start again after `POST /v1/kill/release`. |
| `unknown_run` | 404 | The service knows no run with this id. For the output `factory_state`: no run with this id ever had one. |
| `unknown_output` | 404 | There is no output of this name, or this run does not have it. |
| `output_removed` | 404 | The run had this output, and it was [removed](#removed-outputs) because the run is old; `removed_at` says when. |
| `run_ended` | 409 | The run to stop has already ended; `error` names its status. |
