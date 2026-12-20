// The live demo's kill switch: one Workers KV key that every demo request checks (spec,
// Live demo). The operator flips it from the Cloudflare dashboard, with one wrangler command
// or with the live-demo workflow (docs/live-demo.md); the Worker trips it itself after
// the daily cap was hit twice within 24 hours (gate.ts). Pure: the node tests check it
// with a fake store.

export const KILL_SWITCH_KEY = "kill-switch";

/** The part of a KV namespace the kill switch uses. */
export interface FlagStore {
  get(key: string): Promise<string | null>;
  put(key: string, value: string): Promise<void>;
}

export interface KillSwitch {
  on: boolean;
  /** Why, when it is on: the stored value, or why it is read as on. */
  reason: string | null;
}

const OFF = new Set(["", "off", "false", "0"]);

/**
 * Whether the demo is stopped. Absent, `off`, `false` or `0` is off; any other value is
 * on. Fails closed: when the flag cannot be read the demo counts as stopped.
 */
export async function readKillSwitch(flags: FlagStore): Promise<KillSwitch> {
  let value: string | null;
  try {
    value = await flags.get(KILL_SWITCH_KEY);
  } catch {
    return { on: true, reason: "the kill switch could not be read" };
  }
  if (value === null || OFF.has(value.trim().toLowerCase())) return { on: false, reason: null };
  return { on: true, reason: value.trim().slice(0, 200) };
}

/** Turn the kill switch on, saying why. It stays on until the operator turns it off. */
export async function tripKillSwitch(flags: FlagStore, reason: string): Promise<void> {
  await flags.put(KILL_SWITCH_KEY, `on: ${reason}`);
}
