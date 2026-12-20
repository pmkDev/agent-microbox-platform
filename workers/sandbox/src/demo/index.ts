// The live demo's Worker (spec, Live demo; docs/live-demo.md): lite mode on Cloudflare,
// deployed from CI only with wrangler.demo.jsonc. It is the container backend's Worker
// (src/index.ts: RunSandbox, Registry, DeniedOutbound and the sandbox API, unchanged) plus:
//
//   - the scenario catalog page and its API (app.ts), behind Turnstile, the kill switch and
//     the visitor limits;
//   - DemoGate, one Durable Object holding the limits, the queue and the day's spend;
//   - DemoRun, one Durable Object per sandbox run, which waits for its turn and runs it;
//   - PiiContainer, the PII service's image on Cloudflare Containers (standard-1), started
//     on the first scenario (c) and asleep after five idle minutes;
//   - this module's ModelOutbound, which replaces src/index.ts's: a Durable Object's
//     `ctx.exports` are the exports of the Worker's main module, so RunSandbox installs
//     this metered handler for the model host here, and the plain one under wrangler dev;
//   - a cron trigger that posts spend and kill-switch alerts to Slack.
//
// Everything that decides something is in the pure modules next to this one, which the
// node tests check; this module only wires them to the runtime.

import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";

import sandboxWorker, { DeniedOutbound, type Env, Registry, RunSandbox, blocked } from "../index.ts";
import { newSandboxId } from "../protocol.ts";
import { runAlerts } from "./alerts.ts";
import { handleDemo, type AppDeps } from "./app.ts";
import type { SandboxScenarioId } from "./catalog.ts";
import { readKillSwitch } from "./flags.ts";
import { Gate, type ScenarioId, meter, visitorHash } from "./gate.ts";
import { type MeterDeps, meteredForward } from "./metered.ts";
import { type PiiAnswer, PiiError, type PiiFailure, piiRoundTrip } from "./pii.ts";
import { KEEP_RESULT_MS, type RunRecord, type SandboxApi, advance, newRun, runScenario, traceRun } from "./runs.ts";
import { tracerFrom, type Tracer } from "./trace.ts";
import { verifyTurnstile } from "./turnstile.ts";

export { DeniedOutbound, Registry, RunSandbox };

export interface DemoEnv extends Env {
  GATE: DurableObjectNamespace<DemoGate>;
  RUNS: DurableObjectNamespace<DemoRun>;
  PII: DurableObjectNamespace<PiiContainer>;
  /** Workers KV: the kill switch (flags.ts). */
  DEMO_FLAGS: KVNamespace;
  TURNSTILE_SITE_KEY: string;
  TURNSTILE_SECRET_KEY?: string;
  LANGFUSE_HOST?: string;
  LANGFUSE_PUBLIC_KEY?: string;
  LANGFUSE_SECRET_KEY?: string;
  SLACK_WEBHOOK_URL?: string;
}

const GATE_NAME = "gate";
const PII_NAME = "pii";
const PII_IMAGE = "pii";
const PII_PORT = 8080;
const PII_READY_TIMEOUT_MS = 180_000;
const PII_IDLE_MS = 5 * 60 * 1000;
const CA_PATH = "/etc/cloudflare/certs/cloudflare-containers-ca.crt";

function tracerOf(env: DemoEnv): Tracer {
  return tracerFrom({ host: env.LANGFUSE_HOST, publicKey: env.LANGFUSE_PUBLIC_KEY, secretKey: env.LANGFUSE_SECRET_KEY }, (request) =>
    fetch(request),
  );
}

function gateOf(env: DemoEnv): DurableObjectStub<DemoGate> {
  return env.GATE.getByName(GATE_NAME);
}

function meterDeps(env: DemoEnv, ctx: ExecutionContext): MeterDeps {
  const gate = gateOf(env);
  return {
    upstream: env.MODEL_UPSTREAM,
    credential: env.MODEL_CREDENTIAL ?? "",
    killSwitchOn: async () => (await readKillSwitch(env.DEMO_FLAGS)).on,
    spendAllowed: async () => await gate.spendAllowed(),
    recordSpend: async (usd) => {
      await gate.meter(usd);
    },
    fetch: (request) => fetch(request),
    waitUntil: (promise) => ctx.waitUntil(promise),
    now: Date.now,
  };
}

// --- Outbound handlers ----------------------------------------------------------------------

interface SandboxProps {
  sandbox: string;
}

/** The model host's handler for sandboxes: metered, and traced in full (scenario (d)). */
export class ModelOutbound extends WorkerEntrypoint<DemoEnv, SandboxProps> {
  override async fetch(request: Request): Promise<Response> {
    const sandbox = this.ctx.props.sandbox;
    const tracer = tracerOf(this.env);
    return await meteredForward(request, {
      ...meterDeps(this.env, this.ctx),
      onForward: async () => {
        await this.env.SANDBOX.getByName(sandbox).allow(request.url);
      },
      observe: async (call) => {
        await tracer.generation({
          id: crypto.randomUUID(),
          traceId: sandbox,
          name: call.path,
          model: String(call.request.model),
          startTime: new Date(call.startedAt),
          endTime: new Date(call.endedAt),
          input: { system: call.request.system, messages: call.request.messages },
          output: call.response,
          usage: call.usage,
          costUsd: call.costUsd,
          metadata: { status: call.status, scenario: "coding-task" },
        });
      },
    });
  }
}

/** The model host's handler for the PII container: metered, never traced (scenario (c)). */
export class PiiModelOutbound extends WorkerEntrypoint<DemoEnv> {
  override async fetch(request: Request): Promise<Response> {
    return await meteredForward(request, meterDeps(this.env, this.ctx));
  }
}

/** Every other host the PII container asks for: blocked, logged by host name only. */
export class PiiDeniedOutbound extends WorkerEntrypoint<DemoEnv> {
  override async fetch(request: Request): Promise<Response> {
    const host = new URL(request.url).hostname;
    console.warn({ event: "amp-demo.pii.egress_denied", host });
    return blocked(host);
  }
}

// --- The gate -------------------------------------------------------------------------------

/** The demo's limits, queue and spend, in one instance (gate.ts). */
export class DemoGate extends DurableObject<DemoEnv> {
  readonly #gate: Gate;

  constructor(ctx: DurableObjectState, env: DemoEnv) {
    super(ctx, env);
    this.#gate = new Gate(ctx.storage.kv);
  }

  async admit(address: string, scenario: ScenarioId): Promise<{ ok: true } | { ok: false; retryAfterS: number }> {
    const hash = await visitorHash(this.#gate.salt(Date.now()), address);
    return this.#gate.admit(hash, scenario, Date.now());
  }

  enqueue(runId: string): boolean {
    return this.#gate.enqueue(runId, Date.now());
  }

  claim(runId: string): ReturnType<Gate["claim"]> {
    return this.#gate.claim(runId, Date.now());
  }

  release(runId: string): void {
    this.#gate.release(runId);
  }

  spendAllowed(): boolean {
    return this.#gate.spendAllowed(Date.now());
  }

  async meter(usd: number): Promise<void> {
    const record = await meter(this.#gate, this.env.DEMO_FLAGS, usd, Date.now());
    if (record.capHit) console.warn({ event: "amp-demo.cap.hit", spent_usd: record.spentUsd, tripped: record.trip });
  }

  dueAlerts(killSwitch: { on: boolean; reason: string | null }): ReturnType<Gate["alerts"]> {
    const now = Date.now();
    const due = this.#gate.alerts(now, killSwitch);
    this.#gate.sweep(now);
    return due;
  }
}

// --- One sandbox run ------------------------------------------------------------------------

/** One visitor's sandbox run (runs.ts), named by its run id. */
export class DemoRun extends DurableObject<DemoEnv> {
  async start(runId: string, scenario: SandboxScenarioId): Promise<RunRecord> {
    const record = newRun(runId, scenario, newSandboxId(), 0, Date.now());
    this.ctx.storage.kv.put("run", record);
    await this.ctx.storage.setAlarm(Date.now());
    return record;
  }

  poll(): RunRecord | null {
    const record = this.ctx.storage.kv.get<RunRecord>("run");
    if (record === undefined) return null;
    const polled = { ...record, polledAt: Date.now() };
    this.ctx.storage.kv.put("run", polled);
    return polled;
  }

  override async alarm(): Promise<void> {
    const record = this.ctx.storage.kv.get<RunRecord>("run");
    if (record === undefined) return;
    if (record.state !== "queued" && record.state !== "running") {
      await this.ctx.storage.deleteAll();
      return;
    }
    const gate = gateOf(this.env);
    const { record: next, nextInMs } = await advance(record, {
      claim: async (runId) => await gate.claim(runId),
      release: async (runId) => {
        await gate.release(runId);
      },
      killSwitchOn: async () => (await readKillSwitch(this.env.DEMO_FLAGS)).on,
      execute: async (running) => await this.#execute(running),
      now: Date.now,
    });
    const polledAt = this.ctx.storage.kv.get<RunRecord>("run")?.polledAt ?? next.polledAt;
    this.ctx.storage.kv.put("run", { ...next, polledAt });
    await this.ctx.storage.setAlarm(Date.now() + (nextInMs ?? KEEP_RESULT_MS));
  }

  async #execute(record: RunRecord): Promise<NonNullable<RunRecord["result"]>> {
    const registry = this.env.REGISTRY.getByName("registry");
    const stub = this.env.SANDBOX.getByName(record.sandbox);
    const sandbox: SandboxApi = {
      start: async (name, request, image) => await stub.start(name, request, image),
      exec: async (limit) => await stub.exec(limit),
      collect: async () => await stub.collect(),
      destroy: async () => {
        await stub.destroy();
        await registry.remove(record.sandbox);
      },
    };
    await registry.add(record.sandbox);
    const started = Date.now();
    const result = await runScenario(sandbox, record);
    await traceRun(tracerOf(this.env), record, result, started, Date.now());
    return result;
  }
}

// --- The PII service ------------------------------------------------------------------------

type RoundTrip = { ok: true; answer: PiiAnswer } | { ok: false; code: PiiFailure };

interface PiiState extends DurableObjectState {
  readonly exports: Cloudflare.Exports & {
    readonly PiiModelOutbound: LoopbackForExport<typeof PiiModelOutbound>;
    readonly PiiDeniedOutbound: LoopbackForExport<typeof PiiDeniedOutbound>;
  };
}

/** The PII service's container: one instance, asleep when idle. */
export class PiiContainer extends DurableObject<DemoEnv> {
  readonly #container: Container;
  readonly #exports: PiiState["exports"];
  #starting: Promise<void> | null = null;

  constructor(ctx: PiiState, env: DemoEnv) {
    super(ctx, env);
    if (ctx.container === undefined) throw new Error("the container binding is not configured");
    this.#container = ctx.container;
    this.#exports = ctx.exports;
  }

  /** Scenario (c). The text stays in this call's memory; failures are fixed codes. */
  async roundTrip(text: string, session: string): Promise<RoundTrip> {
    try {
      await this.#ready();
      const token = this.ctx.storage.kv.get<string>("token") ?? "";
      const port = this.#container.getTcpPort(PII_PORT);
      return { ok: true, answer: await piiRoundTrip(text, session, token, (request) => port.fetch(request)) };
    } catch (cause) {
      return { ok: false, code: cause instanceof PiiError ? cause.code : "unavailable" };
    }
  }

  async #ready(): Promise<void> {
    this.#starting ??= this.#start().finally(() => {
      this.#starting = null;
    });
    await this.#starting;
  }

  async #start(): Promise<void> {
    if (!this.#container.running) {
      const image = this.#container.images[PII_IMAGE];
      if (image === undefined) throw new Error("no PII image");
      // A fresh token for every start, which only this object and the container know.
      const token = Array.from(crypto.getRandomValues(new Uint8Array(32)), (byte) => byte.toString(16).padStart(2, "0")).join("");
      this.ctx.storage.kv.put("token", token);
      this.#container.start({
        image,
        enableInternet: false,
        instance: "standard-1",
        env: { AMP_PII_WORKER_TOKEN: token },
        entrypoint: [
          "/opt/amp/venv/bin/amp-pii-service",
          "--upstream",
          `https://${this.env.MODEL_HOST}`,
          "--upstream-ca-file",
          CA_PATH,
          "--worker-token-env",
          "AMP_PII_WORKER_TOKEN",
          "--host",
          "0.0.0.0",
          "--port",
          String(PII_PORT),
          "--store",
          "memory",
          "--ttl-seconds",
          "120",
        ],
      });
      await this.#container.interceptOutboundHttps(this.env.MODEL_HOST, this.#exports.PiiModelOutbound({}));
      await this.#container.interceptOutboundHttps("*", this.#exports.PiiDeniedOutbound({}));
      await this.#container.interceptAllOutboundHttp(this.#exports.PiiDeniedOutbound({}));
      await this.#container.setInactivityTimeout(PII_IDLE_MS);
    }
    const deadline = Date.now() + PII_READY_TIMEOUT_MS;
    const port = this.#container.getTcpPort(PII_PORT);
    for (;;) {
      try {
        // Any answer means it listens; the PII service answers 404 here.
        await port.fetch(new Request("http://pii.internal/ready"));
        return;
      } catch {
        if (Date.now() > deadline || !this.#container.running) throw new Error("the PII service did not start");
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    }
  }
}

// --- The Worker -------------------------------------------------------------------------------

function appDeps(env: DemoEnv): AppDeps {
  const gate = gateOf(env);
  return {
    config: {
      turnstileSiteKey: env.TURNSTILE_SITE_KEY,
      turnstileConfigured: (env.TURNSTILE_SECRET_KEY ?? "").length > 0,
      modelConfigured: (env.MODEL_CREDENTIAL ?? "").length > 0,
      alertsConfigured: (env.SLACK_WEBHOOK_URL ?? "").length > 0,
    },
    flags: env.DEMO_FLAGS,
    gate: {
      admit: async (address, scenario) => await gate.admit(address, scenario),
      enqueue: async (runId) => await gate.enqueue(runId),
      spendAllowed: async () => await gate.spendAllowed(),
    },
    runs: {
      start: async (runId, scenario) => await env.RUNS.getByName(runId).start(runId, scenario),
      poll: async (runId) => await env.RUNS.getByName(runId).poll(),
    },
    pii: {
      roundTrip: async (text, session) => {
        const outcome = await env.PII.getByName(PII_NAME).roundTrip(text, session);
        if (!outcome.ok) throw new PiiError(outcome.code);
        return outcome.answer;
      },
    },
    tracer: tracerOf(env),
    verifyTurnstile: async (token, address) => await verifyTurnstile(token, address, env.TURNSTILE_SECRET_KEY, (request) => fetch(request)),
    newId: () => crypto.randomUUID(),
    now: Date.now,
  };
}

export default {
  async fetch(request: Request, env: DemoEnv): Promise<Response> {
    const demo = await handleDemo(request, appDeps(env));
    // Everything else is the container backend's own API (`/healthz`, `/v1/sandboxes`),
    // behind its API token: the post-deploy egress contract test uses it (docs/live-demo.md).
    return demo ?? (await sandboxWorker.fetch(request, env));
  },

  async scheduled(_controller: ScheduledController, env: DemoEnv): Promise<void> {
    const gate = gateOf(env);
    await runAlerts({
      flags: env.DEMO_FLAGS,
      dueAlerts: async (killSwitch) => await gate.dueAlerts(killSwitch),
      slackWebhookUrl: env.SLACK_WEBHOOK_URL,
      fetch: (request) => fetch(request),
    });
  },
} satisfies ExportedHandler<DemoEnv>;
