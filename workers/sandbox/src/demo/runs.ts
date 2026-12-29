// One sandbox run of the live demo, from the visitor's click to its result: queued until
// the gate gives it one of the two sandboxes, then started, executed, collected and
// destroyed through the container backend's RunSandbox, exactly as lite mode's sandbox
// service drives it. A DemoRun Durable Object holds the record and calls `advance` from
// its alarm. Pure: the node tests check it with a fake sandbox and gate.

import type { ExecOutcome } from "../events.ts";
import type { StartRequest } from "../protocol.ts";
import { fromBase64 } from "../protocol.ts";
import { type RunOutputs, type SandboxScenarioId, type ScenarioResult, SCRIPTED_AGENT, WALL_CLOCK_LIMIT_MS, checkOutcome, taskOf } from "./catalog.ts";
import type { Turn } from "./gate.ts";
import type { Tracer } from "./trace.ts";
import { SCENARIO_BASE_COMMIT, SCENARIO_BUNDLE_BASE64 } from "./scenario-workspace.ts";

/** Polled this often while queued. */
export const QUEUE_POLL_MS = 2_000;
/** A queued run whose visitor stopped asking for it this long ago is dropped. */
export const ABANDONED_AFTER_MS = 60_000;
/** A finished run's record is deleted after this. */
export const KEEP_RESULT_MS = 30 * 60 * 1000;
/** The container image the scripted agent runs in (wrangler.demo.jsonc, AGENT_IMAGES). */
export const SANDBOX_IMAGE = "agent";

export type RunState = "queued" | "running" | "done" | "failed" | "abandoned" | "stopped";

export interface RunRecord {
  runId: string;
  scenario: SandboxScenarioId;
  sandbox: string;
  state: RunState;
  position: number;
  createdAt: number;
  polledAt: number;
  result?: ScenarioResult;
  /** A short reason for the page; never an exception's text. */
  error?: string;
}

type Outcome<T> = { ok: true; value: T } | { ok: false; error: string; message: string };

/** The part of RunSandbox (src/index.ts) a run uses. */
export interface SandboxApi {
  start(
    sandbox: string,
    request: StartRequest,
    containerImage: string,
  ): Promise<Outcome<null>>;
  exec(wallClockLimitMs: number): Promise<Outcome<ExecOutcome>>;
  collect(): Promise<Outcome<RunOutputs>>;
  destroy(): Promise<void>;
}

export interface AdvanceDeps {
  claim(runId: string): Promise<Turn>;
  release(runId: string): Promise<void>;
  killSwitchOn(): Promise<boolean>;
  /** Runs the scenario in its sandbox (runScenario). */
  execute(record: RunRecord): Promise<ScenarioResult>;
  now(): number;
}

export function newRun(runId: string, scenario: SandboxScenarioId, sandbox: string, position: number, now: number): RunRecord {
  return { runId, scenario, sandbox, state: "queued", position, createdAt: now, polledAt: now };
}

/**
 * One step of a run. Returns the new record and when to be called again (null: never).
 * A queued run asks for its turn; a started one is recorded as running first, so the page
 * shows it, and executes on the next step. The slot is released after every execution,
 * whatever happened in it.
 */
export async function advance(record: RunRecord, deps: AdvanceDeps): Promise<{ record: RunRecord; nextInMs: number | null }> {
  if (record.state === "running") {
    try {
      const result = await deps.execute(record);
      return { record: { ...record, state: "done", result }, nextInMs: null };
    } catch {
      return { record: { ...record, state: "failed", error: "the sandbox run failed" }, nextInMs: null };
    } finally {
      await deps.release(record.runId);
    }
  }
  if (record.state !== "queued") return { record, nextInMs: null };
  if (await deps.killSwitchOn()) {
    await deps.release(record.runId);
    return { record: { ...record, state: "stopped", error: "the live demo was stopped" }, nextInMs: null };
  }
  if (record.polledAt <= deps.now() - ABANDONED_AFTER_MS) {
    await deps.release(record.runId);
    return { record: { ...record, state: "abandoned", error: "nobody waited for this run any more" }, nextInMs: null };
  }
  const turn = await deps.claim(record.runId);
  if (turn.state === "queued") return { record: { ...record, position: turn.position }, nextInMs: QUEUE_POLL_MS };
  if (turn.state === "gone") {
    return { record: { ...record, state: "abandoned", error: "the run left the queue" }, nextInMs: null };
  }
  return { record: { ...record, state: "running", position: 0 }, nextInMs: 0 };
}

/** Start, execute, collect and destroy one scenario run in its sandbox. */
export async function runScenario(sandbox: SandboxApi, record: RunRecord): Promise<ScenarioResult> {
  try {
    const started = await sandbox.start(
      record.sandbox,
      {
        runId: record.runId,
        baseCommit: SCENARIO_BASE_COMMIT,
        task: taskOf(record.scenario),
        agent: SCRIPTED_AGENT,
        config: { toolchains: [], limits: [] },
        check: null,
        problem: null,
        bundle: fromBase64(SCENARIO_BUNDLE_BASE64),
      },
      SANDBOX_IMAGE,
    );
    if (!started.ok) throw new Error(`start: ${started.error}`);
    const executed = await sandbox.exec(WALL_CLOCK_LIMIT_MS[record.scenario]);
    if (!executed.ok) throw new Error(`exec: ${executed.error}`);
    const collected = await sandbox.collect();
    if (!collected.ok) throw new Error(`collect: ${collected.error}`);
    return checkOutcome(record.scenario, collected.value);
  } finally {
    await sandbox.destroy();
  }
}

/**
 * A sandbox run's trace: in full, since (a), (b) and (d) run fixed scripts and their
 * results hold no visitor input (user story 72). Its id is the sandbox id, which the model
 * handler gives (d)'s model calls as their trace.
 */
export async function traceRun(tracer: Tracer, record: RunRecord, result: ScenarioResult, startedAt: number, endedAt: number): Promise<void> {
  await tracer.trace({
    id: record.sandbox,
    name: record.scenario,
    timestamp: new Date(startedAt),
    input: { scenario: record.scenario, run_id: record.runId, task: taskOf(record.scenario) },
    output: result,
    metadata: { backend: "container", duration_ms: endedAt - startedAt, passed: result.passed },
    tags: ["live-demo", record.scenario],
  });
}

/** What the visitor's page gets: no sandbox id, no internal error. */
export function publicView(record: RunRecord): Record<string, unknown> {
  return {
    run: record.runId,
    scenario: record.scenario,
    state: record.state,
    ...(record.state === "queued" ? { position: record.position } : {}),
    ...(record.result === undefined ? {} : { result: record.result }),
    ...(record.error === undefined ? {} : { error: record.error }),
  };
}
