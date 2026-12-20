// Fakes for the live demo's node tests: a Durable Object's synchronous KV store, a Workers
// KV namespace, and a console that records what the Worker logs. Each records everything
// written to it, so the canary test can search every sink.

import type { FlagStore } from "../src/demo/flags.ts";
import type { SyncStore } from "../src/demo/gate.ts";

export class MapStore implements SyncStore {
  readonly map = new Map<string, unknown>();
  /** Every value ever put, serialized: what a store kept at any time. */
  readonly written: string[] = [];

  get<T>(key: string): T | undefined {
    return this.map.get(key) as T | undefined;
  }

  put<T>(key: string, value: T): void {
    this.written.push(`${key}=${JSON.stringify(value)}`);
    this.map.set(key, structuredClone(value));
  }

  delete(key: string): boolean {
    return this.map.delete(key);
  }

  *list<T>(options: { prefix: string }): Iterable<[string, T]> {
    for (const key of Array.from(this.map.keys()).sort()) {
      if (key.startsWith(options.prefix)) yield [key, this.map.get(key) as T];
    }
  }
}

export class FakeKv implements FlagStore {
  readonly map = new Map<string, string>();
  readonly written: string[] = [];
  failing = false;

  async get(key: string): Promise<string | null> {
    if (this.failing) throw new Error("KV is down");
    return this.map.get(key) ?? null;
  }

  async put(key: string, value: string): Promise<void> {
    this.written.push(`${key}=${value}`);
    this.map.set(key, value);
  }
}

/** Replace console.log/warn/error while `body` runs; return what was logged. */
export async function capturingConsole<T>(body: () => Promise<T>): Promise<{ value: T; logged: string[] }> {
  const logged: string[] = [];
  const original = { log: console.log, warn: console.warn, error: console.error, info: console.info, debug: console.debug };
  const record = (...args: unknown[]): void => {
    logged.push(args.map((arg) => (typeof arg === "string" ? arg : JSON.stringify(arg, errorFields))).join(" "));
  };
  console.log = record;
  console.warn = record;
  console.error = record;
  console.info = record;
  console.debug = record;
  try {
    return { value: await body(), logged };
  } finally {
    Object.assign(console, original);
  }
}

function errorFields(_key: string, value: unknown): unknown {
  return value instanceof Error ? { name: value.name, message: value.message, stack: value.stack } : value;
}

export const HOUR = 60 * 60 * 1000;
export const DAY = 24 * HOUR;
/** 2026-12-20T10:00:00Z */
export const T0 = Date.UTC(2026, 11, 20, 10, 0, 0);
