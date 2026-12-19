# agent-microbox event files, schema version 1

Event files (`<run_id>.jsonl`) and run summaries (`<run_id>.summary.json`, the `microbox run --json` line) written by agent-microbox's own code, not by hand. The directory is laid out like the exporter's run store, so tests read it through `FilesystemRunStore`.

Source: agent-microbox commit `f6b52ac505ca2f7885dbc73f22dbda0214a4b0fd` (`main`, "Add the deny-by-default loop workflow (#26)"), generated 2026-12-19.

CI artefacts of agent-microbox's L2 jobs (`run-l2-events`, `binary-l2-events`, `loop-run`) could not be downloaded from the build environment (the artefact storage host is not reachable), so the files come from the two paths below. Replace or extend them with L2 artefacts when they can be fetched; keep this table up to date.

| Run id | Scenario | How it was produced |
|---|---|---|
| `20261219T193214Z-c2a603e947f80a03` | `llm-anthropic` profile; DNS, TCP and TLS denials, one allowed intercepted connection, one secret violation; `succeeded` | L1 seam `microbox::run()` with the test-suite `FakeRuntime`, fed the verbatim microsandbox 0.8.4 runtime-log lines committed in agent-microbox `tests/fixtures/runtime-log/microsandbox-0.8.4/` (`icmp-relay-disabled.log`, `dns-denied.log`, `tcp-denied.log`, `tls-denied.log`, `tls-intercept-allowed.log`). The secret violation carries the values of `secret-violation.log` (destination `example.net`, timestamp), with the profile's secret name `CLAUDE_CODE_OAUTH_TOKEN` |
| `20261219T193214Z-d914a65313b91a65` | DNS denials, agent exits 1; `agent_failed` | same, `dns-denied.log`, `exec_exit_code: Ok(1)` |
| `20261219T193214Z-b85fa8c258ae9afd` | TCP denials, wall-clock limit of 300 ms; `limit_reached` | same, `tcp-denied.log`, a hanging agent |
| `20261219T194014Z-7eb8925d1b9a824c` | no KVM; `preflight_failed` | the real `microbox` binary (`cargo build -p microbox-cli`) on a host without `/dev/kvm`: `microbox run --task "echo hi" --events-dir .microbox-runs --json` |
| `20261219T194014Z-93a8701295285488` | `--dev-image` with `CI` set; `image_rejected`, `dev_image: true` | the real binary: `CI=true microbox run --task "echo hi" --dev-image local/test:dev --events-dir .microbox-runs --json` |

The first three were written by `amp_fixtures.rs.txt` in this directory: a throwaway test added to `crates/microbox/tests/` of a detached checkout of that commit and run with `AMP_FIXTURE_OUT=<dir> cargo test -p microbox --test amp_fixtures -- --ignored`. It is not part of agent-microbox. Their summaries keep the temporary `events_file` path of the test run.

Files are verbatim. They hold no secret: the policy's secrets are references only (`env:CLAUDE_CODE_OAUTH_TOKEN`), the runs used the dummy value `dummy-secret-0000`, which appears nowhere here, and the image digest is the test suite's dummy digest.
