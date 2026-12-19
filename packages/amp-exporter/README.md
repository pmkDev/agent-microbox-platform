# amp-exporter

Turns stored agent-microbox event files and run summaries into Prometheus metrics ([spec: Exporter](../../docs/spec/amp.md#components)).

```sh
uv run --locked amp-exporter --runs-dir <dir> [--listen 127.0.0.1] [--port 9464] [--refresh-seconds 30]
```

It reads the whole store at start and every `--refresh-seconds`, and serves the result on `/metrics`. Every metric is recomputed from the whole stored history, so a run read twice is never counted twice. If the store cannot be listed, the last result stays and `amp_exporter_refresh_errors_total` grows.

## Run store

`RunStore` (`store.py`) is the small interface the exporter reads through: `run_ids()`, `read_events(run_id)`, `read_summary(run_id)`. `FilesystemRunStore` reads one directory; an object-storage reader for the sandbox service's MinIO bucket implements the same interface.

Layout: `<run_id>.jsonl` (the event file) and `<run_id>.summary.json` (the `microbox run --json` line). Other names, symbolic links and non-regular files are ignored. Files larger than 16 MiB (events) or 64 KiB (summary) are rejected unread.

## Parser

`events.py` accepts only `schema_version` 1 and treats every field as untrusted. A run is rejected as a whole, counted in `amp_exporter_parse_errors_total{reason}` and otherwise ignored when:

| Reason | When |
|---|---|
| `unknown_schema_version` | any record (or the summary) has a `schema_version` other than the integer 1, or none |
| `malformed` | empty, not UTF-8, a line that is not one JSON object (truncated, `NaN`, too deeply nested), or a summary of more than one line |
| `invalid_record` | missing or wrongly typed envelope (`run_id`, `ts`, `type`) or a field the exporter uses; an unknown denial `kind`; two `run_finished` |
| `run_id_mismatch` | records of more than one run, or a file stored under another run id |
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
| `amp_microbox_runs_total` | counter | `status` (agent-microbox's ten run statuses, or `(other)`) |
| `amp_microbox_run_duration_seconds` | histogram | `status`; from `run_finished.duration_ms` |
| `amp_exporter_parse_errors_total` | counter | `reason` (table above) |
| `amp_exporter_label_values_folded_total` | counter | `label` (`destination`, `secret`) |
| `amp_exporter_refresh_errors_total` | counter | none |
| `amp_exporter_accepted_schema_version` | gauge | `schema_version` |

A run without an event file counts its summary's status, without a duration.

**Label cardinality is bounded.** Destinations and secret names come from what the guest tried to reach. Destinations become a lower-case hostname or a canonical IP address; anything else (non-ASCII, spaces, quotes, scoped IPv6, longer than 253 characters) is `(invalid)`. Secret names must look like environment variable names. The first 200 destinations and 20 secret names, in the order the history first shows them, keep their own series; later ones share `(other)` and are counted in `amp_exporter_label_values_folded_total`. Since the history only grows, a value never moves between its own series and `(other)`. `amp_microbox_first_seen_hosts_total` counts before folding, so it stays exact.

Per-scenario baselines over the last 50 runs (ADR-0007) are not computed here; that is the drift block.
