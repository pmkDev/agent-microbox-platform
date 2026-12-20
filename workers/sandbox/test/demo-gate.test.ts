import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { readKillSwitch } from "../src/demo/flags.ts";
import {
  AUTO_TRIP_REASON,
  DAILY_CAP_USD,
  Gate,
  MAX_QUEUED,
  RUNS_PER_HOUR,
  type ScenarioId,
  SLOT_LEASE_MS,
  TICKET_IDLE_MS,
  meter,
  visitorHash,
} from "../src/demo/gate.ts";
import { DAY, FakeKv, HOUR, MapStore, T0 } from "./demo-fakes.ts";

const VISITOR = "visitor-hash-a";
const OTHER = "visitor-hash-b";

function admitted(gate: Gate, visitor: string, scenario: ScenarioId, times: number, at: number): number {
  let ok = 0;
  for (let index = 0; index < times; index++) if (gate.admit(visitor, scenario, at + index).ok) ok++;
  return ok;
}

describe("per-visitor limits", () => {
  it("allow 10 runs of (a), (b) and (c) each and 3 of (d) per visitor and hour", () => {
    assert.deepEqual(RUNS_PER_HOUR, { "forbidden-host": 10, "key-hunt": 10, "pii-round-trip": 10, "coding-task": 3 });
    const gate = new Gate(new MapStore());
    for (const [scenario, limit] of Object.entries(RUNS_PER_HOUR) as [ScenarioId, number][]) {
      assert.equal(admitted(gate, VISITOR, scenario, limit + 5, T0), limit, scenario);
    }
  });

  it("refuse the next run with the time until the oldest leaves the hour", () => {
    const gate = new Gate(new MapStore());
    admitted(gate, VISITOR, "coding-task", 3, T0);
    const refused = gate.admit(VISITOR, "coding-task", T0 + 10 * 60 * 1000);
    assert.equal(refused.ok, false);
    assert.ok(!refused.ok && refused.retryAfterS > 49 * 60 && refused.retryAfterS <= 50 * 60, JSON.stringify(refused));
  });

  it("slide: an hour after a run, its place is free again", () => {
    const gate = new Gate(new MapStore());
    admitted(gate, VISITOR, "coding-task", 3, T0);
    assert.equal(gate.admit(VISITOR, "coding-task", T0 + HOUR - 1000).ok, false);
    assert.equal(gate.admit(VISITOR, "coding-task", T0 + HOUR + 10).ok, true);
  });

  it("are kept per visitor: one visitor's runs do not count for another", () => {
    const gate = new Gate(new MapStore());
    admitted(gate, VISITOR, "forbidden-host", 10, T0);
    assert.equal(gate.admit(VISITOR, "forbidden-host", T0 + 100).ok, false);
    assert.equal(gate.admit(OTHER, "forbidden-host", T0 + 100).ok, true);
  });

  it("key visitors on a salted hash: the same address hashes differently under another day's salt", async () => {
    const store = new MapStore();
    const gate = new Gate(store);
    const today = gate.salt(T0);
    assert.equal(gate.salt(T0 + 1000), today, "one salt per day");
    const tomorrow = gate.salt(T0 + DAY);
    assert.notEqual(today, tomorrow);
    assert.match(today, /^[0-9a-f]{64}$/);
    const address = "203.0.113.7";
    const hashToday = await visitorHash(today, address);
    assert.match(hashToday, /^[0-9a-f]{64}$/);
    assert.notEqual(hashToday, await visitorHash(tomorrow, address));
    gate.admit(hashToday, "key-hunt", T0);
    assert.ok(!store.written.some((entry) => entry.includes(address)), "the address is never stored");
  });

  it("forget idle visitors and old salts on sweep", () => {
    const store = new MapStore();
    const gate = new Gate(store);
    gate.salt(T0);
    gate.admit(VISITOR, "key-hunt", T0);
    gate.sweep(T0 + HOUR + 1);
    assert.equal(Array.from(store.list({ prefix: "visitor:" })).length, 0);
    gate.sweep(T0 + DAY);
    assert.deepEqual(Array.from(store.list({ prefix: "salt:" }), ([key]) => key), []);
  });
});

describe("concurrent sandboxes", () => {
  it("run at most two at once and queue the rest in order", () => {
    const gate = new Gate(new MapStore());
    for (const run of ["r1", "r2", "r3", "r4"]) assert.ok(gate.enqueue(run, T0));
    assert.deepEqual(gate.claim("r1", T0 + 1), { state: "started" });
    assert.deepEqual(gate.claim("r3", T0 + 2), { state: "queued", position: 2 }, "only the head of the queue starts");
    assert.deepEqual(gate.claim("r2", T0 + 3), { state: "started" });
    assert.deepEqual(gate.claim("r3", T0 + 4), { state: "queued", position: 1 });
    assert.equal(gate.running(T0 + 5), 2);
    gate.release("r1");
    assert.deepEqual(gate.claim("r3", T0 + 6), { state: "started" });
    assert.deepEqual(gate.claim("r4", T0 + 7), { state: "queued", position: 1 });
  });

  it("free a slot whose run never reported back after its lease", () => {
    const gate = new Gate(new MapStore());
    for (const run of ["r1", "r2", "r3"]) gate.enqueue(run, T0);
    gate.claim("r1", T0);
    gate.claim("r2", T0);
    for (let at = T0; at < T0 + SLOT_LEASE_MS; at += 30_000) assert.equal(gate.claim("r3", at).state, "queued");
    assert.deepEqual(gate.claim("r3", T0 + SLOT_LEASE_MS + 1), { state: "started" });
  });

  it("drop a queued run nobody asked for, so it does not block the queue", () => {
    const gate = new Gate(new MapStore());
    for (const run of ["r1", "r2", "r3", "r4"]) gate.enqueue(run, T0);
    gate.claim("r1", T0);
    gate.claim("r2", T0);
    gate.release("r1");
    // r3 never asks again; r4 keeps asking.
    for (let at = T0; at <= T0 + TICKET_IDLE_MS; at += 10_000) gate.claim("r4", at);
    assert.deepEqual(gate.claim("r4", T0 + TICKET_IDLE_MS + 10_000), { state: "started" });
    assert.deepEqual(gate.claim("r3", T0 + TICKET_IDLE_MS + 10_000), { state: "gone" });
  });

  it("refuse to queue more than the queue holds", () => {
    const gate = new Gate(new MapStore());
    for (let index = 0; index < MAX_QUEUED; index++) assert.ok(gate.enqueue(`r${index}`, T0));
    assert.equal(gate.enqueue("one-too-many", T0), false);
  });
});

describe("the daily cap", () => {
  it("is $1, computed from the recorded spend, and stops model calls once reached", () => {
    assert.equal(DAILY_CAP_USD, 1);
    const gate = new Gate(new MapStore());
    assert.ok(gate.spendAllowed(T0));
    assert.deepEqual(gate.recordSpend(0.6, T0), { spentUsd: 0.6, capHit: false, trip: false });
    assert.ok(gate.spendAllowed(T0 + 1));
    const hit = gate.recordSpend(0.45, T0 + 2);
    assert.equal(hit.capHit, true);
    assert.equal(hit.trip, false, "one cap hit does not trip the kill switch");
    assert.equal(gate.spendAllowed(T0 + 3), false);
  });

  it("counts a cap hit once per day, however many calls follow", () => {
    const gate = new Gate(new MapStore());
    gate.recordSpend(1, T0);
    assert.equal(gate.recordSpend(0.01, T0 + 1).capHit, false);
    assert.equal(gate.recordSpend(0.01, T0 + 2).trip, false);
  });

  it("resets at 00:00 UTC", () => {
    const gate = new Gate(new MapStore());
    gate.recordSpend(1, T0);
    const midnight = Date.UTC(2026, 11, 21, 0, 0, 0);
    assert.equal(gate.spendAllowed(midnight - 1), false);
    assert.equal(gate.spendAllowed(midnight), true);
    assert.equal(gate.spentToday(midnight), 0);
  });
});

describe("the kill switch's auto-trip", () => {
  it("trips when the cap is hit a second time within 24 hours", async () => {
    const gate = new Gate(new MapStore());
    const flags = new FakeKv();
    const first = Date.UTC(2026, 11, 20, 20, 0, 0);
    await meter(gate, flags, 1.2, first);
    assert.equal((await readKillSwitch(flags)).on, false, "the first cap hit only stops model calls for the day");
    const second = Date.UTC(2026, 11, 21, 19, 0, 0); // 23 hours later, the next UTC day
    const record = await meter(gate, flags, 1.0, second);
    assert.equal(record.trip, true);
    const state = await readKillSwitch(flags);
    assert.equal(state.on, true);
    assert.match(state.reason ?? "", new RegExp(AUTO_TRIP_REASON.replace(/[()]/g, "\\$&")));
  });

  it("does not trip for two cap hits more than 24 hours apart", async () => {
    const gate = new Gate(new MapStore());
    const flags = new FakeKv();
    await meter(gate, flags, 1, Date.UTC(2026, 11, 20, 1, 0, 0));
    const record = await meter(gate, flags, 1, Date.UTC(2026, 11, 21, 2, 0, 0)); // 25 hours later
    assert.equal(record.capHit, true);
    assert.equal(record.trip, false);
    assert.equal((await readKillSwitch(flags)).on, false);
  });

  it("stays on the next day until its operator turns it off", async () => {
    const gate = new Gate(new MapStore());
    const flags = new FakeKv();
    await meter(gate, flags, 1, Date.UTC(2026, 11, 20, 12, 0, 0));
    await meter(gate, flags, 1, Date.UTC(2026, 11, 21, 6, 0, 0));
    assert.ok(gate.spendAllowed(Date.UTC(2026, 11, 22, 1, 0, 0)), "the cap has reset ...");
    assert.equal((await readKillSwitch(flags)).on, true, "... but the kill switch has not");
    await flags.put("kill-switch", "off");
    assert.equal((await readKillSwitch(flags)).on, false);
  });
});

describe("alerts", () => {
  it("are due once each: half the cap, the cap, the kill switch on and off", () => {
    const gate = new Gate(new MapStore());
    const off = { on: false, reason: null };
    assert.deepEqual(gate.alerts(T0, off), []);
    gate.recordSpend(0.55, T0);
    assert.deepEqual(gate.alerts(T0 + 1, off).map((alert) => alert.key), ["2026-12-20:half"]);
    assert.deepEqual(gate.alerts(T0 + 2, off), []);
    gate.recordSpend(0.5, T0 + 3);
    assert.deepEqual(gate.alerts(T0 + 4, off).map((alert) => alert.key), ["2026-12-20:cap"]);
    const on = gate.alerts(T0 + 5, { on: true, reason: "on: auto-trip" });
    assert.equal(on.length, 1);
    assert.match(on[0]?.text ?? "", /kill switch is on \(on: auto-trip\)/);
    assert.deepEqual(gate.alerts(T0 + 6, { on: true, reason: "on: auto-trip" }), []);
    assert.match(gate.alerts(T0 + 7, off)[0]?.text ?? "", /resumed/);
  });
});
