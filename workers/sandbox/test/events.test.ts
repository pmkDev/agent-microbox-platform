import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { denial, event, runFinished, summarize, toJsonl } from "../src/events.ts";

const now = new Date("2026-12-19T19:32:14.362Z");
const runId = "20261219T193214Z-b85fa8c258ae9afd";

describe("a denial", () => {
  it("is a dns denial of the name for a host name, with the port", () => {
    const record = denial(runId, new URL("https://Forbidden.Example./x"), now);
    assert.equal(record.schema_version, 1);
    assert.equal(record.type, "denial");
    assert.equal(record.kind, "dns");
    assert.equal(record.destination, "forbidden.example");
    assert.equal(record.port, 443);
    assert.equal(record.protocol, "https");
  });

  it("is a tcp denial for an address literal", () => {
    assert.equal(denial(runId, new URL("http://1.1.1.1/"), now).kind, "tcp");
    const v6 = denial(runId, new URL("http://[2606:4700::1111]:8080/"), now);
    assert.equal(v6.kind, "tcp");
    assert.equal(v6.destination, "2606:4700::1111");
    assert.equal(v6.port, 8080);
  });
});

describe("the summary", () => {
  const events = [
    event(runId, "run_started", now),
    denial(runId, new URL("https://forbidden.example/"), now),
    denial(runId, new URL("http://1.1.1.1/"), now),
  ];

  it("counts the denials the handlers recorded", () => {
    const summary = summarize(runId, events, { exitCode: 0, limitReached: false }, 1234.4, 1000);
    assert.equal(summary.status, "succeeded");
    assert.equal(summary.exit_code, 0);
    assert.equal(summary.error, null);
    assert.equal(summary.duration_ms, 1234);
    assert.deepEqual(summary.denials, { dns: 1, tcp: 1, secret_violation: 0 });
  });

  it("is agent_failed with the exit code for a non-zero exit", () => {
    const summary = summarize(runId, events, { exitCode: 3, limitReached: false }, 1, 1000);
    assert.equal(summary.status, "agent_failed");
    assert.equal(summary.exit_code, 7);
    assert.match(summary.error ?? "", /code 3/);
  });

  it("is limit_reached when the wall clock ended the task", () => {
    const summary = summarize(runId, events, { exitCode: null, limitReached: true }, 1, 1000);
    assert.equal(summary.status, "limit_reached");
    assert.equal(summary.exit_code, 5);
  });

  it("is internal_error when the run was stopped, with the denials until then", () => {
    const summary = summarize(runId, events, { exitCode: null, limitReached: false, stopped: true }, 1, 1000);
    assert.equal(summary.status, "internal_error");
    assert.equal(summary.exit_code, 1);
    assert.match(summary.error ?? "", /stopped/);
    assert.deepEqual(summary.denials, { dns: 1, tcp: 1, secret_violation: 0 });
  });

  it("becomes a run_finished record without the envelope's fields twice and without a null error", () => {
    const summary = summarize(runId, events, { exitCode: 0, limitReached: false }, 1, 1000);
    const record = runFinished(summary, now);
    assert.equal(record.type, "run_finished");
    assert.equal(record.run_id, runId);
    assert.equal("error" in record, false);
    assert.deepEqual(record.denials, summary.denials);
    const lines = toJsonl([...events, record]).split("\n");
    assert.equal(lines.length, 5);
    assert.equal(lines.at(-1), "");
  });
});
