// The run's event file and summary, in agent-microbox's event schema (version 1), which
// the exporter reads (packages/amp-exporter, docs/sandbox-service.md). Pure: the node
// tests check it directly.

export const EVENT_SCHEMA_VERSION = 1;

export type EventRecord = {
  schema_version: number;
  run_id: string;
  ts: string;
  type: string;
} & Record<string, unknown>;

/** agent-microbox's run statuses and exit codes that this backend can end with. */
export const Status = {
  succeeded: 0,
  internal_error: 1,
  limit_reached: 5,
  patch_rejected: 6,
  agent_failed: 7,
} as const;
export type StatusName = keyof typeof Status;

export interface ExecOutcome {
  /** The agent's exit code, null when it did not exit on its own. */
  exitCode: number | null;
  limitReached: boolean;
  /** The run was stopped while the task ran. */
  stopped?: boolean;
  /** Why the patch was refused (patch.ts), when it was. */
  patchRejected?: string;
}

export interface RunSummary {
  schema_version: number;
  run_id: string;
  status: StatusName;
  exit_code: number;
  error: string | null;
  duration_ms: number;
  denials: { dns: number; tcp: number; secret_violation: number };
}

export function timestamp(now: Date): string {
  return now.toISOString();
}

export function event(runId: string, type: string, now: Date, fields: Record<string, unknown> = {}): EventRecord {
  return { schema_version: EVENT_SCHEMA_VERSION, run_id: runId, ts: timestamp(now), type, ...fields };
}

const IPV4 = /^\d{1,3}(\.\d{1,3}){3}$/;

/**
 * A request an outbound handler refused. A name is a `dns` denial (no handler for that
 * name), an address literal a `tcp` denial, as agent-microbox reports them.
 */
export function denial(runId: string, url: URL, now: Date): EventRecord {
  const host = url.hostname.replace(/^\[|\]$/g, "").replace(/\.$/, "").toLowerCase();
  const literal = IPV4.test(host) || host.includes(":");
  return event(runId, "denial", now, {
    kind: literal ? "tcp" : "dns",
    destination: host,
    ...(literal ? { ip: host } : {}),
    port: url.port === "" ? (url.protocol === "https:" ? 443 : 80) : Number(url.port),
    protocol: url.protocol.replace(/:$/, ""),
    observed_at: timestamp(now),
  });
}

export function egressAllowed(runId: string, url: URL, now: Date): EventRecord {
  return event(runId, "egress_allowed", now, {
    destination: url.hostname.toLowerCase(),
    port: url.port === "" ? 443 : Number(url.port),
  });
}

export function limitReached(runId: string, limitMs: number, now: Date): EventRecord {
  return event(runId, "limit_reached", now, { limit: "wall_clock", limit_ms: limitMs });
}

/** The summary, as the fake backend and agent-microbox give it, from the run's events. */
export function summarize(
  runId: string,
  events: readonly EventRecord[],
  outcome: ExecOutcome,
  durationMs: number,
  wallClockLimitMs: number,
): RunSummary {
  let status: StatusName;
  let error: string | null;
  if (outcome.stopped) {
    // As agent-microbox ends a run whose box is stopped.
    status = "internal_error";
    error = "stopped before the task had ended";
  } else if (outcome.limitReached) {
    status = "limit_reached";
    error = `wall-clock limit of ${wallClockLimitMs} ms reached`;
  } else if (outcome.exitCode !== 0) {
    status = "agent_failed";
    error = `the agent exited with code ${outcome.exitCode}`;
  } else if (outcome.patchRejected !== undefined) {
    status = "patch_rejected";
    error = outcome.patchRejected;
  } else {
    status = "succeeded";
    error = null;
  }
  const kinds = events.filter((record) => record.type === "denial").map((record) => record.kind);
  return {
    schema_version: EVENT_SCHEMA_VERSION,
    run_id: runId,
    status,
    exit_code: Status[status],
    error,
    duration_ms: Math.max(0, Math.round(durationMs)),
    denials: {
      dns: kinds.filter((kind) => kind === "dns").length,
      tcp: kinds.filter((kind) => kind === "tcp").length,
      secret_violation: 0,
    },
  };
}

/** The `run_finished` record for a summary: its facts, without the envelope, no null error. */
export function runFinished(summary: RunSummary, now: Date): EventRecord {
  const { schema_version: _version, run_id: runId, error, ...facts } = summary;
  return event(runId, "run_finished", now, { ...facts, ...(error === null ? {} : { error }) });
}

export function toJsonl(events: readonly EventRecord[]): string {
  return events.map((record) => `${JSON.stringify(record)}\n`).join("");
}
