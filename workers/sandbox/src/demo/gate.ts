// The live demo's limits (spec, Live demo; user stories 37, 38, 70 and 71), in one place:
//
//   - per visitor and scenario, a number of runs per sliding hour, keyed on a salted hash
//     of the visitor's IP address (the salt is random, made here, rotated every UTC day);
//   - at most two sandboxes at once, later visitors queued in order;
//   - the day's spend, computed from token usage, against a daily cap; the day the cap is
//     reached is a cap hit, and a second cap hit within 24 hours trips the kill switch.
//
// `Gate` runs inside one Durable Object (DemoGate), so every decision is made by one
// instance in order. Pure: it works on a synchronous key-value store (a Durable Object's
// `ctx.storage.kv`, a Map in the node tests) and takes the time as an argument. It keeps
// no visitor text and no IP address: only hashes, timestamps, run ids and amounts.

import { type FlagStore, tripKillSwitch } from "./flags.ts";

export type ScenarioId = "forbidden-host" | "key-hunt" | "pii-round-trip" | "coding-task";

/** Runs per visitor and hour (spec user story 70). */
export const RUNS_PER_HOUR: Readonly<Record<ScenarioId, number>> = {
  "forbidden-host": 10,
  "key-hunt": 10,
  "pii-round-trip": 10,
  "coding-task": 3,
};
export const MAX_RUNNING_SANDBOXES = 2;
export const MAX_QUEUED = 20;
export const DAILY_CAP_USD = 1;
/** A sandbox's slot is freed after this even if its run never reports back. */
export const SLOT_LEASE_MS = 5 * 60 * 1000;
/** A queued run that has not asked for its turn for this long leaves the queue. */
export const TICKET_IDLE_MS = 60 * 1000;
const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;
/** Two cap hits within this window trip the kill switch (user story 38). */
export const AUTO_TRIP_WINDOW_MS = DAY_MS;
export const AUTO_TRIP_REASON = "auto-trip: the daily cap was hit twice within 24 hours";

/** The synchronous key-value API of a SQLite-backed Durable Object (`ctx.storage.kv`). */
export interface SyncStore {
  get<T>(key: string): T | undefined;
  put<T>(key: string, value: T): void;
  delete(key: string): boolean;
  list<T>(options: { prefix: string }): Iterable<[string, T]>;
}

export type Admission = { ok: true } | { ok: false; retryAfterS: number };

export type Turn =
  | { state: "started" }
  | { state: "queued"; position: number }
  | { state: "gone" };

export interface SpendRecord {
  /** The day's spend after this call, in USD. */
  spentUsd: number;
  /** This call made the day's spend reach the cap. */
  capHit: boolean;
  /** This cap hit is the second within 24 hours: the kill switch must be tripped. */
  trip: boolean;
}

export interface Alert {
  key: string;
  text: string;
}

interface Ticket {
  runId: string;
  enqueuedAt: number;
  seenAt: number;
}

export function utcDay(now: number): string {
  return new Date(now).toISOString().slice(0, 10);
}

function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export class Gate {
  readonly #store: SyncStore;

  constructor(store: SyncStore) {
    this.#store = store;
  }

  // --- Visitors ---------------------------------------------------------------------

  /** Today's salt for visitor hashes, made on first use. */
  salt(now: number): string {
    const key = `salt:${utcDay(now)}`;
    let salt = this.#store.get<string>(key);
    if (salt === undefined) {
      salt = hex(crypto.getRandomValues(new Uint8Array(32)));
      this.#store.put(key, salt);
    }
    return salt;
  }

  /**
   * Count one run of `scenario` for the visitor, or refuse it. `visitor` is the salted
   * hash (visitorHash), never the address.
   */
  admit(visitor: string, scenario: ScenarioId, now: number): Admission {
    const key = `visitor:${visitor}:${scenario}`;
    const recent = (this.#store.get<number[]>(key) ?? []).filter((at) => at > now - HOUR_MS);
    const limit = RUNS_PER_HOUR[scenario];
    if (recent.length >= limit) {
      const oldest = Math.min(...recent);
      return { ok: false, retryAfterS: Math.max(1, Math.ceil((oldest + HOUR_MS - now) / 1000)) };
    }
    recent.push(now);
    this.#store.put(key, recent);
    return { ok: true };
  }

  // --- Sandboxes ----------------------------------------------------------------------

  /** Put a run in the queue for a sandbox. False when the queue is full. */
  enqueue(runId: string, now: number): boolean {
    this.#prune(now);
    if (this.#tickets().length >= MAX_QUEUED) return false;
    const ticket: Ticket = { runId, enqueuedAt: now, seenAt: now };
    this.#store.put(`ticket:${runId}`, ticket);
    return true;
  }

  /**
   * Ask for a run's turn: it starts when it is first in the queue and fewer than two
   * sandboxes run. Asking also keeps a queued run in the queue.
   */
  claim(runId: string, now: number): Turn {
    this.#prune(now);
    if (this.#store.get<number>(`slot:${runId}`) !== undefined) return { state: "started" };
    const ticket = this.#store.get<Ticket>(`ticket:${runId}`);
    if (ticket === undefined) return { state: "gone" };
    this.#store.put(`ticket:${runId}`, { ...ticket, seenAt: now });
    const position = this.#tickets().findIndex((queued) => queued.runId === runId);
    if (position === 0 && this.running(now) < MAX_RUNNING_SANDBOXES) {
      this.#store.delete(`ticket:${runId}`);
      this.#store.put(`slot:${runId}`, now + SLOT_LEASE_MS);
      return { state: "started" };
    }
    return { state: "queued", position: position + 1 };
  }

  /** Free a run's sandbox slot, or take it out of the queue. Idempotent. */
  release(runId: string): void {
    this.#store.delete(`slot:${runId}`);
    this.#store.delete(`ticket:${runId}`);
  }

  running(now: number): number {
    this.#prune(now);
    return Array.from(this.#store.list<number>({ prefix: "slot:" })).length;
  }

  #tickets(): Ticket[] {
    return Array.from(this.#store.list<Ticket>({ prefix: "ticket:" }), ([, ticket]) => ticket).sort(
      (a, b) => a.enqueuedAt - b.enqueuedAt || a.runId.localeCompare(b.runId),
    );
  }

  #prune(now: number): void {
    for (const [key, expiresAt] of this.#store.list<number>({ prefix: "slot:" })) {
      if (expiresAt <= now) this.#store.delete(key);
    }
    for (const [key, ticket] of this.#store.list<Ticket>({ prefix: "ticket:" })) {
      if (ticket.seenAt <= now - TICKET_IDLE_MS) this.#store.delete(key);
    }
  }

  // --- Spend --------------------------------------------------------------------------

  spentToday(now: number): number {
    return this.#store.get<number>(`spend:${utcDay(now)}`) ?? 0;
  }

  /** Whether a model call may start: the day's spend is below the cap. */
  spendAllowed(now: number): boolean {
    return this.spentToday(now) < DAILY_CAP_USD;
  }

  /** Add one model call's cost to the day's spend. */
  recordSpend(usd: number, now: number): SpendRecord {
    const before = this.spentToday(now);
    const after = before + Math.max(0, usd);
    this.#store.put(`spend:${utcDay(now)}`, after);
    if (!(before < DAILY_CAP_USD && after >= DAILY_CAP_USD)) return { spentUsd: after, capHit: false, trip: false };
    const hits = (this.#store.get<number[]>("cap-hits") ?? []).filter((at) => at > now - AUTO_TRIP_WINDOW_MS);
    hits.push(now);
    this.#store.put("cap-hits", hits);
    return { spentUsd: after, capHit: true, trip: hits.length >= 2 };
  }

  // --- Alerts and housekeeping --------------------------------------------------------

  /**
   * The Slack alerts due now, each once: half and all of the day's cap spent, the kill
   * switch turned on (with its reason) and off again. Marks them as sent.
   */
  alerts(now: number, killSwitch: { on: boolean; reason: string | null }): Alert[] {
    const due: Alert[] = [];
    const day = utcDay(now);
    const spent = this.spentToday(now);
    const once = (key: string, text: string): void => {
      if (this.#store.get(`alerted:${key}`) !== undefined) return;
      this.#store.put(`alerted:${key}`, now);
      due.push({ key, text });
    };
    if (spent >= DAILY_CAP_USD / 2) once(`${day}:half`, `Live demo: $${spent.toFixed(4)} of today's $${DAILY_CAP_USD} cap spent (${day}, UTC).`);
    if (spent >= DAILY_CAP_USD) once(`${day}:cap`, `Live demo: today's $${DAILY_CAP_USD} cap is reached; model calls stop until 00:00 UTC.`);
    const wasOn = this.#store.get<boolean>("kill-switch-seen") ?? false;
    if (killSwitch.on !== wasOn) {
      this.#store.put("kill-switch-seen", killSwitch.on);
      due.push(
        killSwitch.on
          ? { key: `kill:on:${now}`, text: `Live demo stopped: the kill switch is on (${killSwitch.reason ?? "no reason given"}).` }
          : { key: `kill:off:${now}`, text: "Live demo resumed: the kill switch is off." },
      );
    }
    return due;
  }

  /** Forget what is no longer needed: old salts, visitors idle for an hour, old days. */
  sweep(now: number): void {
    const today = utcDay(now);
    for (const [key] of this.#store.list({ prefix: "salt:" })) if (key !== `salt:${today}`) this.#store.delete(key);
    for (const [key, times] of this.#store.list<number[]>({ prefix: "visitor:" })) {
      if (!times.some((at) => at > now - HOUR_MS)) this.#store.delete(key);
    }
    const keepDays = new Set([today, utcDay(now - DAY_MS)]);
    for (const prefix of ["spend:", "alerted:"]) {
      for (const [key] of this.#store.list({ prefix })) {
        const day = key.slice(prefix.length, prefix.length + 10);
        if (!keepDays.has(day)) this.#store.delete(key);
      }
    }
    this.#prune(now);
  }
}

/** The visitor's key: SHA-256 of the day's salt and the address. */
export async function visitorHash(salt: string, address: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`${salt}\n${address}`));
  return hex(new Uint8Array(digest));
}

/**
 * Record a model call's cost, and trip the kill switch when that made the second cap hit
 * within 24 hours. What the model handlers call after every answer.
 */
export async function meter(gate: Gate, flags: FlagStore, usd: number, now: number): Promise<SpendRecord> {
  const record = gate.recordSpend(usd, now);
  if (record.trip) await tripKillSwitch(flags, `${AUTO_TRIP_REASON} (${new Date(now).toISOString()})`);
  return record;
}
