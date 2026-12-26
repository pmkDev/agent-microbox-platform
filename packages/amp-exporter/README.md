# amp-exporter

Turns stored agent-microbox event files and run summaries into Prometheus metrics ([spec: Exporter](../../docs/spec/amp.md#components)).

```sh
uv run --locked amp-exporter --runs-dir <dir> [--layout flat|sandbox-service] [--baseline-runs 50] \
  [--listen 127.0.0.1] [--port 9464] [--refresh-seconds 30]
```

In the cluster it reads the sandbox service's run store (`--layout sandbox-service`), mounted read-only from the sandbox service's PersistentVolumeClaim.

It reads the whole store at start and every `--refresh-seconds`, and serves the result on `/metrics`. Every metric is recomputed from the whole stored history, so a run read twice is never counted twice. If the store cannot be listed, the last result stays and `amp_exporter_refresh_errors_total` grows.

## Run store

`RunStore` (`store.py`) is the small interface the exporter reads through: `run_ids()`, `read_events(run_id)`, `read_summary(run_id)`, `read_metadata(run_id)`. Two layouts implement it, both directories (the sandbox service's run store is a volume, not object storage):

| Layout | Class | Files |
|---|---|---|
| `flat` | `FilesystemRunStore` | `<run_id>.jsonl` (the event file), `<run_id>.summary.json` (the `microbox run --json` line), `<run_id>.run.json` (AMP's run metadata) |
| `sandbox-service` | `SandboxServiceRunStore` | what the sandbox service writes: `runs/<run_id>/events.jsonl`, `summary.json`, `run.json` |

Other names, symbolic links and non-regular files are ignored. Files larger than 16 MiB (events) or 64 KiB (summary, metadata) are rejected unread.

## Parser

`events.py` accepts only `schema_version` 1 and treats every field as untrusted. AMP's run metadata (`run.json`) is AMP's own object with its own version field, `amp_run_metadata` (1); its `scenario` is `null` or a name of 1-63 characters of `a-z`, `0-9` and `-`, its `status`, when there is one, a non-empty text. A run is rejected as a whole, counted in `amp_exporter_parse_errors_total{reason}` and otherwise ignored when:

| Reason | When |
|---|---|
| `unknown_schema_version` | any record (or the summary) has a `schema_version` other than the integer 1, or none; the metadata an `amp_run_metadata` other than 1 |
| `malformed` | empty, not UTF-8, a line that is not one JSON object (truncated, `NaN`, too deeply nested), or a summary of more than one line |
| `invalid_record` | missing or wrongly typed envelope (`run_id`, `ts`, `type`) or a field the exporter uses; an unknown denial `kind`; two `run_finished`; a metadata `scenario` of the wrong shape |
| `run_id_mismatch` | records of more than one run, or a file (metadata too) stored under another run id |
| `count_mismatch` | the `run_finished` `denials` counts differ from the `denial` and `secret_violation` records (a lost or added record) |
| `summary_mismatch` | the summary's `status` or `exit_code` differs from `run_finished` |
| `too_large`, `unreadable` | the store refused the file |

Record types and fields it does not use are ignored, because agent-microbox adds them without a version bump (its INV-51). The parser tests run against real agent-microbox files in [`tests/fixtures/microbox-events-v1/`](tests/fixtures/microbox-events-v1/README.md), which records where each comes from.

## Metrics

| Series | Type | Labels |
|---|---|---|
| `amp_microbox_denials_total` | counter | `destination`, `kind` (`dns`, `tcp`) |
| `amp_microbox_secret_violations_total` | counter | `secret` (name, never a value), `destination` |
| `amp_microbox_first_seen_hosts_total` | counter | none: destinations (of denials, allowed connections and secret violations) never seen before in the stored history |
| `amp_microbox_runs_total` | counter | `status` (agent-microbox's run statuses, `stopped`, `killed`, or `(other)`) |
| `amp_microbox_run_duration_seconds` | histogram | `status`; from `run_finished.duration_ms` |
| `amp_exporter_parse_errors_total` | counter | `reason` (table above) |
| `amp_exporter_label_values_folded_total` | counter | `label` (`destination`, `secret`, `scenario`) |
| `amp_exporter_refresh_errors_total` | counter | none |
| `amp_exporter_accepted_schema_version` | gauge | `schema_version` |

A run without an event file counts its summary's status, without a duration. When AMP's run metadata has a `status`, that one counts, because a run can end otherwise than its agent did: one that somebody [stopped](../../docs/run-interface.md#stopping-a-run) or killed counts as `stopped` or `killed`, also without an event file, and joins no drift baseline. A run that is still `running` its checks counts under no status yet, only its denials do. If the sandbox service crashes then, it stays so.

**Label cardinality is bounded.** Destinations and secret names come from what the guest tried to reach. Destinations become a lower-case hostname or a canonical IP address; anything else (non-ASCII, spaces, quotes, scoped IPv6, longer than 253 characters) is `(invalid)`. Secret names must look like environment variable names. The first 200 destinations and 20 secret names, in the order the history first shows them, keep their own series; later ones share `(other)` and are counted in `amp_exporter_label_values_folded_total`. Since the history only grows, a value never moves between its own series and `(other)`. `amp_microbox_first_seen_hosts_total` counts before folding, so it stays exact.

## Drift baselines

A run whose [large outputs were deleted](../../docs/sandbox-service.md#what-stays-of-a-run) counts as before, here and in every metric: the event file, the summary and the metadata, all that the exporter reads, stay.

Behavioral drift is counted in runs, not days ([ADR-0007](../../docs/adr/0007-drift-split-by-data-location.md)): Prometheus ranges are time-based and the platform is often off, so the exporter computes the baselines from the stored runs (`drift.py`). For each scenario (runs with a `scenario` in their metadata and a `run_finished`, in run-id order), it takes the newest run and the up to `--baseline-runs` (50) runs before it. Signals per run:

| Signal | Value |
|---|---|
| `denied_hosts` | distinct destinations the runtime denied |
| `first_seen_hosts` | distinct destinations (denied, allowed, of a secret violation) that no earlier stored run of the same scenario tried; 0 for the scenario's first run |
| `duration_seconds` | `run_finished.duration_ms` / 1000 |
| `pii_detection_rate` | PII values the PII service detected per model request of the run: `pii.detections` / `pii.model_requests` from the run's metadata. Only runs whose model calls went through the PII service have it (full mode's microVM backend; not lite mode's container backend, whose model path does not pass the PII service, nor the fake one); the others have no rate and are not in its baseline |

| Series | Type | Labels |
|---|---|---|
| `amp_drift_baseline_runs` | gauge | `scenario`: runs in the baseline (0 to 50) |
| `amp_drift_baseline_signal_runs` | gauge | `scenario`, `signal`: runs in the baseline that have the signal (all of them, but for `pii_detection_rate` only those with model calls through the PII service) |
| `amp_drift_latest` | gauge | `scenario`, `signal`, `run_id`: the newest run's value; no `pii_detection_rate` when it has none |
| `amp_drift_baseline_mean`, `_stddev` (population), `_min`, `_max` | gauge | `scenario`, `signal`; absent while the baseline holds no run with the signal |

Scenario names are validated again here and bounded like the other labels: the first 50 scenarios keep their own series, later ones get no baseline (counted in `amp_exporter_label_values_folded_total{label="scenario"}`). The alert rules that compare the newest run with its baseline, and the minimum-runs guard (20 baseline runs, for the PII detection rate 20 that have it), are in [`deploy/charts/amp-monitoring/rules/drift.yaml`](../../deploy/charts/amp-monitoring/rules/drift.yaml); `tests/test_drift_rules.py` runs `promtool test rules` on them ([`tests/drift-rules.test.yaml`](tests/drift-rules.test.yaml)) with the promtool of the deployed Prometheus image, through Docker (or the binary `AMP_PROMTOOL` names), and fails without either.
