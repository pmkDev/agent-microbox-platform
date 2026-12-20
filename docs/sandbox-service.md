# Sandbox service, SandboxBackend and the `amp` CLI

Status: T1 with the fake backend. The microVM and container backends come later. Spec: [Components](spec/amp.md#components), [seam 2](spec/amp.md#seams).

## Packages

| Package | What it holds |
|---|---|
| `packages/amp-sandbox` | The `SandboxBackend` interface and its types (`amp_sandbox.backend`), `open_sandbox` / `execute_run` (`amp_sandbox.run`), the fake backend (`amp_sandbox.fake`) and the reusable contract suite (`amp_sandbox.testing.contract`). |
| `packages/amp-sandbox-service` | The ASGI service (`amp_sandbox_service.app`), agent definition loading, the object store interface, and the `amp-sandbox-service` server command. |
| `packages/amp-cli` | The `amp` command. |

## SandboxBackend

`start(RunRequest) -> SandboxId`, `exec(SandboxId) -> ExecResult`, `collect(SandboxId) -> RunOutputs`, `destroy(SandboxId)`, and `live() -> frozenset[SandboxId]`, which lists the sandboxes that exist, so destroy can be checked and `amp kill` can reach every sandbox.

- A `RunRequest` carries the run id, the deployed `AgentDefinition` (name, image, profiles, secret source), the workspace repository, the base commit (full hex id) and the task.
- `RunOutputs` hold the patch (`git diff --binary` against the base commit; empty unless the agent exited 0), the event file (JSONL in agent-microbox's event schema, `schema_version` 1) and the `RunSummary` (the facts of `run_finished`: status, exit code, error, duration, denial counts, with agent-microbox's status names and exit codes).
- A failed `start` leaves no sandbox. `destroy` is idempotent and safe while `exec` runs; `collect` on a destroyed sandbox raises `SandboxGoneError`.
- `open_sandbox` destroys the sandbox however its block ends; `execute_run` is start, exec, collect inside it.

### Contract suite

A backend's tests subclass `BackendContract` and provide `make_backend(BackendConfig)`. The suite proves: a forbidden host is blocked and reported as a `denial` event; the agent's model key is `dummy-secret-0000` and the credential the backend holds never appears in the patch, events or summary (also when it is in the driving process's environment); the patch applies to the base commit; the event file comes back; the sandbox is gone after success, agent failure, a wall-clock limit, an exception in the caller, a failed start and a destroy during `exec`.

### Fake backend

Real git and a real child process per sandbox, in a temporary directory, with git's data kept outside the agent's directory. The task gets a scrubbed environment: the dummy model key, and every HTTP(S) proxy variable pointing at a per-sandbox deny-all proxy that answers 403 and records a `denial` (`kind` `dns`). It is not a security boundary: a task that ignores the proxy variables is not stopped.

## Sandbox service

```sh
amp-sandbox-service --agents agents.toml --store-dir runs/ [--backend fake] [--wall-clock-limit 1800] [--host 127.0.0.1] [--port 8080]
```

Agent definitions come only from the `--agents` file (the ConfigMap in the cluster). Every key is required and no other is allowed; a bad file stops startup.

```toml
[agents.claude-code]
image = "microbox-claude"
profiles = ["amp-host-service"]
secret_source = "key-proxy"
```

| Endpoint | Behaviour |
|---|---|
| `POST /runs` | Body: exactly `agent` (a deployed definition's name), `workspace_repository`, `base_commit`, `task`, and optionally `scenario`: the catalog scenario the run belongs to (`forbidden-host`, `key-hunt`, `pii-round-trip` or `coding-task`, [GLOSSARY](../GLOSSARY.md)), which its [drift baseline](setup.md#monitoring) is kept per; any other value is refused with 422. Answers 202 `{"run_id", "status": "running"}`. Any other field (`image`, `profiles`, `secret_source`, an inline definition, ...) and an unknown agent are refused with 422; a body that is not JSON with 400. |
| `GET /runs` | All runs. |
| `GET /runs/<id>` | One run: request fields (`scenario` is `null` when none was given), `status` (`running`, an agent-microbox status, or `killed`), `exit_code`, `error`, and `outputs` (object keys of `patch`, `events`, `summary`, `metadata`). 404 for an unknown id. |
| `POST /kill` | Marks every running run `killed` and destroys every sandbox of the backend. Answers `{"killed_runs", "destroyed_sandboxes"}`. Making the key proxy refuse calls joins with the key proxy. |

Run ids have agent-microbox's format (`YYYYMMDDTHHMMSSZ-<16 hex>`). Outputs are stored under `runs/<run id>/` (`patch.diff`, `events.jsonl`, `summary.json`) through the `ObjectStore` interface: in memory, or on a filesystem, in the cluster a volume (not MinIO, which exists only with monitoring; spec revision of 2026-12-20). Beside them, `run.json` holds AMP's run metadata, `{"amp_run_metadata": 1, "run_id", "scenario", "agent"}`: the event file and the summary stay exactly agent-microbox's, so the scenario never enters its event schema. In the cluster the store directory is a PersistentVolumeClaim the exporter mounts read-only. Object keys that could leave the store (`..`, absolute, empty segments) are refused. Runs are executed on worker threads (2 by default); stopping the service destroys every sandbox.

## `amp`

```sh
amp [--url URL] run --agent NAME --workspace REPO --base COMMIT --task CMD [--scenario NAME] [--no-wait] [--timeout S]
amp [--url URL] runs                 # run id, status, scenario (- for none), agent, task
amp [--url URL] kill
```

`--scenario` names the run's catalog scenario; the sandbox service checks it. `--url` defaults to `AMP_SANDBOX_URL`, then `http://127.0.0.1:8080`. `amp run` waits and exits with the run's exit code (a killed run exits 1); `--no-wait` exits 0 once the run is accepted. A refused request exits 2 and prints the service's reason; an unreachable service exits 1. `amp run <scenario>` runs a scenario of the catalog against a deployed platform and prints its result as JSON (exit 0 when it passed); only `pii-round-trip`, scenario (c), exists so far ([docs/setup.md](setup.md#the-smoke-test)).
