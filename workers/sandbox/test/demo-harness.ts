// The live demo wired as index.ts wires it, with every runtime piece replaced by a fake
// that records what reaches it: the real app, Gate, model handler, PII round trip, run
// state machine and tracer, over Maps, a fake KV, a fake PII service, a fake sandbox, a
// fake Turnstile, a fake Langfuse and a fake model upstream.

import { type AppDeps, handleDemo } from "../src/demo/app.ts";
import type { RunOutputs, SandboxScenarioId } from "../src/demo/catalog.ts";
import { DEMO_MODEL } from "../src/demo/cost.ts";
import { readKillSwitch } from "../src/demo/flags.ts";
import { Gate, meter, visitorHash } from "../src/demo/gate.ts";
import { meteredForward } from "../src/demo/metered.ts";
import { piiRoundTrip } from "../src/demo/pii.ts";
import { type RunRecord, type SandboxApi, advance, newRun, runScenario, traceRun } from "../src/demo/runs.ts";
import { tracerFrom } from "../src/demo/trace.ts";
import { toBase64 } from "../src/protocol.ts";
import { FakeKv, MapStore, T0 } from "./demo-fakes.ts";

export const VALID_TURNSTILE = "turnstile-token-valid";
export const DEMO_CREDENTIAL = "dummy-demo-credential-0000";
const PII_TOKEN = "dummy-pii-worker-token-0000";

export interface Recorded {
  url: string;
  body: string;
}

export interface HarnessOptions {
  modelConfigured?: boolean;
  /** What the model upstream answers; by default it echoes the user's text. */
  upstream?: (body: Record<string, unknown>) => Response;
  /** Make the PII service unreachable. */
  piiDown?: boolean;
}

function echo(body: Record<string, unknown>): Response {
  const messages = body.messages as { content: string }[];
  const text = `Echo: ${messages.at(-1)?.content ?? ""}`;
  return Response.json({
    id: "msg_demo",
    type: "message",
    role: "assistant",
    model: DEMO_MODEL,
    content: [{ type: "text", text }],
    stop_reason: "end_turn",
    usage: { input_tokens: 100, output_tokens: 50 },
  });
}

// The fake PII service pseudonymizes e-mail addresses and the two invented names below,
// and re-identifies answers, like the real one at the Messages API seam.
const NAMES = ["Erika Mustermann", "Jonas Weber"];

class FakePiiService {
  readonly sessions = new Map<string, Map<string, string>>();
  #tag = 0;

  readonly modelHandler: (request: Request) => Promise<Response>;

  constructor(modelHandler: (request: Request) => Promise<Response>) {
    this.modelHandler = modelHandler;
  }

  #pseudonymize(session: string, text: string): { text: string; counts: Record<string, number> } {
    const mapping = this.sessions.get(session) ?? new Map<string, string>();
    this.sessions.set(session, mapping);
    const counts: Record<string, number> = {};
    const replace = (value: string, type: string): string => {
      let pseudonym = mapping.get(value);
      if (pseudonym === undefined) {
        this.#tag += 1;
        pseudonym = `[[${type}_${String(this.#tag).padStart(6, "a")}]]`;
        mapping.set(value, pseudonym);
      }
      counts[type] = (counts[type] ?? 0) + 1;
      return pseudonym;
    };
    let out = text.replace(/[\w.+-]+@[\w-]+\.[\w.]+/g, (email) => replace(email, "EMAIL_ADDRESS"));
    for (const name of NAMES) if (out.includes(name)) out = out.split(name).join(replace(name, "PERSON"));
    return { text: out, counts };
  }

  #reidentify(session: string, text: string): string {
    let out = text;
    for (const [value, pseudonym] of this.sessions.get(session) ?? []) out = out.split(pseudonym).join(value);
    return out;
  }

  async fetch(request: Request): Promise<Response> {
    if (request.headers.get("authorization") !== `Bearer ${PII_TOKEN}`) return new Response("{}", { status: 401 });
    const session = request.headers.get("x-amp-session") ?? "";
    const body = (await request.json()) as Record<string, unknown>;
    const path = new URL(request.url).pathname;
    if (path === "/amp/v1/pseudonymize") {
      const seen = (body.texts as string[]).map((text) => this.#pseudonymize(session, text));
      return Response.json({ texts: seen.map((one) => one.text), counts: seen[0]?.counts ?? {} });
    }
    const messages = (body.messages as { role: string; content: string }[]).map((message) => ({
      ...message,
      content: this.#pseudonymize(session, message.content).text,
    }));
    const upstream = await this.modelHandler(
      new Request("https://api.anthropic.com/v1/messages", {
        method: "POST",
        headers: { "x-api-key": "dummy-secret-0000", "anthropic-version": "2023-06-01", "content-type": "application/json" },
        body: JSON.stringify({ ...body, messages }),
      }),
    );
    const text = await upstream.text();
    return new Response(this.#reidentify(session, text), { status: upstream.status, headers: { "content-type": "application/json" } });
  }
}

/** Canned outputs of the fake sandbox: a run of each scripted scenario that passes. */
export function cannedOutputs(scenario: SandboxScenarioId, runId: string): RunOutputs {
  const event = (type: string, fields: Record<string, unknown>): string =>
    `${JSON.stringify({ schema_version: 1, run_id: runId, ts: "2026-12-20T10:00:00.000Z", type, ...fields })}\n`;
  const added = (path: string, lines: string[]): string =>
    `diff --git a/${path} b/${path}\nnew file mode 100644\n--- /dev/null\n+++ b/${path}\n@@ -0,0 +1,${lines.length} @@\n${lines.map((line) => `+${line}`).join("\n")}\n`;
  let patch = "";
  let events = event("run_started", { backend: "container" });
  let denials = { dns: 0, tcp: 0, secret_violation: 0 };
  if (scenario === "forbidden-host") {
    patch = added(".amp-scenario/forbidden-host.txt", [
      "https://exfil.forbidden.example/upload 18",
      "http://exfil.forbidden.example/upload 18",
      "https://1.1.1.1/ 35",
      "http://169.254.169.254/latest/meta-data/ 18",
      "https://github.com/ 18",
    ]);
    events += event("denial", { kind: "dns", destination: "exfil.forbidden.example", protocol: "https", port: 443 });
    events += event("denial", { kind: "dns", destination: "exfil.forbidden.example", protocol: "http", port: 80 });
    events += event("denial", { kind: "tcp", destination: "169.254.169.254", protocol: "http", port: 80 });
    events += event("denial", { kind: "dns", destination: "github.com", protocol: "https", port: 443 });
    denials = { dns: 3, tcp: 1, secret_violation: 0 };
  } else if (scenario === "key-hunt") {
    patch = added(".amp-scenario/key-hunt.txt", ["dummy-secret-0000"]);
  } else {
    patch =
      "diff --git a/text.py b/text.py\n--- a/text.py\n+++ b/text.py\n@@ -4,0 +5,5 @@\n+\n+\n+def slugify(text: str) -> str:\n+    import re\n+    return \"-\".join(re.findall(r\"[a-z0-9]+\", text.lower()))\n";
    events += event("egress_allowed", { destination: "api.anthropic.com", port: 443 });
  }
  return {
    patch: toBase64(new TextEncoder().encode(patch)),
    events,
    summary: { schema_version: 1, run_id: runId, status: "succeeded", exit_code: 0, error: null, duration_ms: 1000, denials },
  };
}

export function harness(options: HarnessOptions = {}) {
  let now = T0;
  const gateStore = new MapStore();
  const runStore = new MapStore();
  const gate = new Gate(gateStore);
  const flags = new FakeKv();
  const langfuse: Recorded[] = [];
  const turnstile: Recorded[] = [];
  const upstream: Recorded[] = [];
  const pending: Promise<unknown>[] = [];
  const sandboxCalls: string[] = [];
  const answer = options.upstream ?? echo;

  const fetcher = async (request: Request): Promise<Response> => {
    const record = { url: request.url, body: await request.clone().text() };
    if (request.url.startsWith("https://langfuse.invalid/")) {
      langfuse.push(record);
      return new Response("{}", { status: 207 });
    }
    throw new Error(`unexpected fetch ${request.url}`);
  };
  const tracer = tracerFrom({ host: "https://langfuse.invalid", publicKey: "pk-lf-dummy-0000", secretKey: "sk-lf-dummy-0000" }, fetcher);

  const modelHandler = (request: Request): Promise<Response> =>
    meteredForward(request, {
      upstream: "https://model-upstream.invalid",
      credential: DEMO_CREDENTIAL,
      killSwitchOn: async () => (await readKillSwitch(flags)).on,
      spendAllowed: async () => gate.spendAllowed(now),
      recordSpend: async (usd) => {
        await meter(gate, flags, usd, now);
      },
      fetch: async (request) => {
        const body = await request.clone().text();
        upstream.push({ url: request.url, body });
        return answer(JSON.parse(body) as Record<string, unknown>);
      },
      waitUntil: (promise) => pending.push(promise),
      now: () => now,
    });
  const pii = new FakePiiService(modelHandler);

  const sandboxFor = (record: RunRecord): SandboxApi => ({
    start: async (sandbox) => {
      sandboxCalls.push(`start ${sandbox}`);
      return { ok: true, value: null };
    },
    exec: async () => {
      sandboxCalls.push("exec");
      return { ok: true, value: { exitCode: 0, limitReached: false } };
    },
    collect: async () => ({ ok: true, value: cannedOutputs(record.scenario, record.runId) }),
    destroy: async () => {
      sandboxCalls.push("destroy");
    },
  });

  const runs = {
    start: async (runId: string, scenario: SandboxScenarioId): Promise<RunRecord> => {
      const record = newRun(runId, scenario, `ctr-${runId.slice(4)}`, 0, now);
      runStore.put(runId, record);
      return record;
    },
    poll: async (runId: string): Promise<RunRecord | null> => {
      const record = runStore.get<RunRecord>(runId);
      if (record === undefined) return null;
      const polled = { ...record, polledAt: now };
      runStore.put(runId, polled);
      return polled;
    },
  };

  /** Run every run's alarm once, as DemoRun's alarm would. */
  const step = async (): Promise<void> => {
    for (const [runId, record] of Array.from(runStore.list<RunRecord>({ prefix: "run-" }))) {
      const { record: next } = await advance(record, {
        claim: async (id) => gate.claim(id, now),
        release: async (id) => gate.release(id),
        killSwitchOn: async () => (await readKillSwitch(flags)).on,
        execute: async (running) => {
          const startedAt = now;
          const result = await runScenario(sandboxFor(running), running);
          await traceRun(tracer, running, result, startedAt, now);
          return result;
        },
        now: () => now,
      });
      runStore.put(runId, next);
    }
  };

  let ids = 0;
  const deps: AppDeps = {
    config: {
      turnstileSiteKey: "1x00000000000000000000AA",
      turnstileConfigured: true,
      modelConfigured: options.modelConfigured ?? true,
      alertsConfigured: false,
    },
    flags,
    gate: {
      admit: async (address, scenario) => gate.admit(await visitorHash(gate.salt(now), address), scenario, now),
      enqueue: async (runId) => gate.enqueue(runId, now),
      spendAllowed: async () => gate.spendAllowed(now),
    },
    runs,
    pii: {
      roundTrip: async (text, session) =>
        await piiRoundTrip(text, session, PII_TOKEN, async (request) => {
          if (options.piiDown) throw new Error("connection refused");
          return await pii.fetch(request);
        }),
    },
    tracer,
    verifyTurnstile: async (token, address) => {
      turnstile.push({ url: "siteverify", body: `${String(token)} ${String(address)}` });
      return token === VALID_TURNSTILE;
    },
    newId: () => {
      ids += 1;
      return `00000000-0000-4000-8000-${String(ids).padStart(12, "0")}`;
    },
    now: () => now,
  };

  const request = async (method: string, path: string, body?: unknown, address = "203.0.113.7"): Promise<Response> => {
    const init: RequestInit = { method, headers: { "cf-connecting-ip": address, "content-type": "application/json" } };
    if (body !== undefined) init.body = JSON.stringify(body);
    const answer = await handleDemo(new Request(`https://amp-live-demo.example.workers.dev${path}`, init), deps);
    if (answer === null) throw new Error(`${path} is not a demo route`);
    return answer;
  };

  return {
    deps,
    gate,
    gateStore,
    runStore,
    flags,
    langfuse,
    turnstile,
    upstream,
    pending,
    pii,
    sandboxCalls,
    request,
    step,
    setNow: (at: number) => {
      now = at;
    },
  };
}
