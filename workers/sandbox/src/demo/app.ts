// The live demo's public HTTP surface (spec, Live demo): the scenario catalog page and its
// small API. Every request reads the kill switch first. A run needs a fresh Turnstile
// token, then passes the visitor's hourly limit for its scenario; a model scenario also
// needs budget left. Sandbox scenarios queue for one of the two sandboxes and are polled;
// scenario (c) runs within its request, so the visitor's text is never stored.
//
// Pure: the Worker (index.ts) wires in Durable Objects, KV and fetch; the node tests wire
// in fakes, including the real Gate over a Map.

import { CATALOG, type SandboxScenarioId, isSandboxScenario, scenarioId } from "./catalog.ts";
import { costUsd } from "./cost.ts";
import { type FlagStore, readKillSwitch } from "./flags.ts";
import type { Admission, ScenarioId } from "./gate.ts";
import { renderPage } from "./page.ts";
import { type PiiAnswer, PiiError, type PiiFailure, visitorText } from "./pii.ts";
import { type RunRecord, publicView } from "./runs.ts";
import { type Tracer, traceMetadataOnly } from "./trace.ts";

export interface DemoConfig {
  turnstileSiteKey: string;
  /** Whether the Worker holds a Turnstile secret; without one no run starts. */
  turnstileConfigured: boolean;
  /** Whether the Worker holds the demo's model key; without one (c) and (d) do not start. */
  modelConfigured: boolean;
  /** Whether Slack alerts are configured (shown on the page as a notice only). */
  alertsConfigured: boolean;
}

export interface GateApi {
  /** Count one run for the visitor at this address (hashed inside the gate), or refuse it. */
  admit(address: string, scenario: ScenarioId): Promise<Admission>;
  enqueue(runId: string): Promise<boolean>;
  spendAllowed(): Promise<boolean>;
}

export interface RunsApi {
  start(runId: string, scenario: SandboxScenarioId): Promise<RunRecord>;
  /** The run, and a note that its visitor still waits; null when it does not exist. */
  poll(runId: string): Promise<RunRecord | null>;
}

export interface PiiApi {
  roundTrip(text: string, session: string): Promise<PiiAnswer>;
}

export interface AppDeps {
  config: DemoConfig;
  flags: FlagStore;
  gate: GateApi;
  runs: RunsApi;
  pii: PiiApi;
  tracer: Tracer;
  verifyTurnstile(token: unknown, address: string | null): Promise<boolean>;
  newId(): string;
  now(): number;
}

const MAX_BODY = 4096;
const RUN_ID = /^run-[0-9a-f]{32}$/;
const SECURITY_HEADERS = {
  "x-content-type-options": "nosniff",
  "referrer-policy": "no-referrer",
  "cache-control": "no-store",
};

/** The answer to a demo request, or null when the path is not the demo's. */
export async function handleDemo(request: Request, deps: AppDeps): Promise<Response | null> {
  const url = new URL(request.url);
  const isPage = url.pathname === "/";
  if (!isPage && !url.pathname.startsWith("/api/")) return null;
  const killSwitch = await readKillSwitch(deps.flags);
  if (isPage) {
    if (request.method !== "GET") return json(405, { error: "method not allowed" });
    const nonce = deps.newId().replace(/[^A-Za-z0-9]/g, "");
    return new Response(renderPage({ siteKey: deps.config.turnstileSiteKey, nonce, stopped: killSwitch.on }), {
      headers: {
        ...SECURITY_HEADERS,
        "content-type": "text/html; charset=utf-8",
        "content-security-policy": [
          "default-src 'none'",
          `script-src 'nonce-${nonce}' https://challenges.cloudflare.com`,
          `style-src 'nonce-${nonce}'`,
          "frame-src https://challenges.cloudflare.com",
          "connect-src 'self'",
          "img-src 'self' data:",
          "base-uri 'none'",
          "form-action 'none'",
          "frame-ancestors 'none'",
        ].join("; "),
      },
    });
  }
  if (url.pathname === "/api/status" && request.method === "GET") {
    return json(200, {
      stopped: killSwitch.on,
      budget_left: killSwitch.on ? false : await deps.gate.spendAllowed(),
      tracing: deps.tracer.enabled,
      alerts: deps.config.alertsConfigured,
      turnstile: deps.config.turnstileConfigured,
      model: deps.config.modelConfigured,
      scenarios: CATALOG,
    });
  }
  if (killSwitch.on) return json(503, { error: "stopped", message: "The live demo is stopped by its operator's kill switch." });
  if (url.pathname === "/api/runs" && request.method === "POST") return await startRun(request, deps);
  const polled = /^\/api\/runs\/([^/]+)$/.exec(url.pathname);
  if (polled !== null && request.method === "GET") {
    const runId = polled[1] ?? "";
    if (!RUN_ID.test(runId)) return json(404, { error: "no such run" });
    const record = await deps.runs.poll(runId);
    return record === null ? json(404, { error: "no such run" }) : json(200, publicView(record));
  }
  return json(404, { error: "not found" });
}

async function startRun(request: Request, deps: AppDeps): Promise<Response> {
  const body = await readBody(request);
  if (body === null) return json(400, { error: "bad_request", message: "The request is not a small JSON object." });
  const scenario = scenarioId(body.scenario);
  if (scenario === null) return json(400, { error: "bad_request", message: "No such scenario." });
  let text: string | null = null;
  if (scenario === "pii-round-trip") {
    const checked = visitorText(body.text);
    if ("problem" in checked) return json(400, { error: "bad_request", message: `${capitalize(checked.problem)}.` });
    text = checked.text;
  }
  const address = request.headers.get("cf-connecting-ip");
  if (!(await deps.verifyTurnstile(body.turnstile, address))) {
    return json(403, { error: "turnstile", message: "The Turnstile check failed. Please solve it again." });
  }
  const usesModel = scenario === "pii-round-trip" || scenario === "coding-task";
  if (usesModel && !deps.config.modelConfigured) {
    return json(503, { error: "unconfigured", message: "The demo's model key is not set up yet." });
  }
  if (usesModel && !(await deps.gate.spendAllowed())) {
    return json(429, { error: "budget", message: "Today's model budget for the demo is used up. It resets at 00:00 UTC." });
  }
  const admission = await deps.gate.admit(address ?? "unknown", scenario);
  if (!admission.ok) {
    return json(
      429,
      { error: "limit", message: `You reached this scenario's hourly limit. Try again in ${Math.ceil(admission.retryAfterS / 60)} min.` },
      { "retry-after": String(admission.retryAfterS) },
    );
  }
  if (text !== null) return await piiRun(text, deps);
  if (!isSandboxScenario(scenario)) return json(400, { error: "bad_request", message: "No such scenario." });
  const runId = `run-${deps.newId().replace(/-/g, "")}`;
  if (!(await deps.gate.enqueue(runId))) {
    return json(503, { error: "busy", message: "Too many visitors are waiting. Please try again in a few minutes." });
  }
  const record = await deps.runs.start(runId, scenario);
  console.log({ event: "amp-demo.run.queued", scenario });
  return json(202, publicView(record));
}

const PII_FAILURES: Readonly<Record<PiiFailure, [number, string]>> = {
  unavailable: [503, "The PII service is not available right now. Please try again in a minute."],
  refused: [502, "The PII service refused the request."],
  budget: [429, "The model budget is used up, or the PII service is busy. Please try again later."],
  stopped: [503, "The live demo is stopped by its operator's kill switch."],
};

async function piiRun(text: string, deps: AppDeps): Promise<Response> {
  const run = `run-${deps.newId().replace(/-/g, "")}`;
  const started = deps.now();
  let answer: PiiAnswer;
  try {
    answer = await deps.pii.roundTrip(text, run);
  } catch (cause) {
    const code: PiiFailure = cause instanceof PiiError ? cause.code : "unavailable";
    console.warn({ event: "amp-demo.pii.failed", code });
    const [status, message] = PII_FAILURES[code];
    return json(status, { error: code, message });
  }
  const latencyMs = deps.now() - started;
  const cost = costUsd(answer.usage);
  await traceMetadataOnly(deps.tracer, {
    id: run,
    timestamp: new Date(started),
    inputLength: Array.from(text).length,
    entityCounts: answer.entityCounts,
    latencyMs,
    costUsd: cost,
    usage: answer.usage,
  });
  console.log({ event: "amp-demo.pii.done", latency_ms: latencyMs });
  return json(200, {
    run,
    scenario: "pii-round-trip",
    state: "done",
    result: {
      model_saw: answer.modelSaw,
      entity_counts: answer.entityCounts,
      answer: answer.answer,
      latency_ms: latencyMs,
      cost_usd: cost,
    },
  });
}

async function readBody(request: Request): Promise<Record<string, unknown> | null> {
  if (Number(request.headers.get("content-length") ?? "0") > MAX_BODY) return null;
  const text = await request.text();
  if (text.length > MAX_BODY) return null;
  try {
    const parsed = JSON.parse(text) as unknown;
    return typeof parsed === "object" && parsed !== null && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...SECURITY_HEADERS, "content-type": "application/json", ...headers },
  });
}
