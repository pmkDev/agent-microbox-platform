// Scenario (c) stores no visitor text anywhere (spec user story 72, the ticket's acceptance
// criterion). A canary goes into the visitor's text, through the demo as index.ts wires it
// (app, gate, PII round trip, metered model handler, tracer, alerts) on the success path and
// on every failure path; then every sink is searched for it: the console (Workers Logs),
// Workers KV, the gate's and the runs' Durable Object storage, Langfuse, Slack, Turnstile,
// and every error the visitor gets back. The PII container's own logs are searched by
// packages/amp-pii-service/tests/test_live_demo.py.

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runAlerts } from "../src/demo/alerts.ts";
import { KILL_SWITCH_KEY } from "../src/demo/flags.ts";
import { T0, capturingConsole } from "./demo-fakes.ts";
import { VALID_TURNSTILE, harness, type HarnessOptions } from "./demo-harness.ts";

const CANARY = "canary-7f3a9c1e-visitor-text";
const CANARY_EMAIL = "canary.visitor.7f3a9c1e@example.com";
const TEXT = `Please forward ${CANARY} to Erika Mustermann, ${CANARY_EMAIL}.`;
const FRAGMENTS = [CANARY, CANARY_EMAIL, "7f3a9c1e", "Erika Mustermann"];

interface Run {
  status: number;
  body: string;
  sinks: Record<string, string[]>;
}

async function runScenarioC(options: HarnessOptions, prepare?: (demo: ReturnType<typeof harness>) => Promise<void>): Promise<Run> {
  const demo = harness(options);
  await prepare?.(demo);
  const slack: string[] = [];
  const { value, logged } = await capturingConsole(async () => {
    const answer = await demo.request("POST", "/api/runs", { scenario: "pii-round-trip", turnstile: VALID_TURNSTILE, text: TEXT });
    const body = await answer.text();
    await Promise.all(demo.pending);
    // The scheduled Worker's run afterwards: alerts to Slack, then the gate's sweep.
    await runAlerts({
      flags: demo.flags,
      dueAlerts: async (killSwitch) => demo.gate.alerts(Date.now(), killSwitch),
      slackWebhookUrl: "https://hooks.slack.com/services/dummy-0000",
      fetch: async (request) => {
        slack.push(await request.text());
        return new Response("ok");
      },
    });
    return { status: answer.status, body };
  });
  return {
    ...value,
    sinks: {
      console: logged,
      kv: demo.flags.written,
      "gate storage": demo.gateStore.written,
      "run storage": demo.runStore.written,
      langfuse: demo.langfuse.map((call) => call.body),
      slack,
      turnstile: demo.turnstile.map((call) => call.body),
      "model upstream (the demo key's provider)": demo.upstream.map((call) => call.body),
    },
  };
}

function assertNoVisitorText(run: Run, { allowUpstream }: { allowUpstream: boolean }): void {
  for (const [sink, entries] of Object.entries(run.sinks)) {
    if (allowUpstream && sink.startsWith("model upstream")) continue;
    for (const entry of entries) {
      for (const fragment of FRAGMENTS) assert.ok(!entry.includes(fragment), `${sink} holds visitor text: ${entry}`);
    }
  }
}

describe("scenario (c) stores no visitor text", () => {
  it("on success: the canary reaches the model and the visitor, and no sink", async () => {
    const run = await runScenarioC({});
    assert.equal(run.status, 200);
    // Positive controls: the canary did pass through, so its absence elsewhere means something.
    assert.ok(run.body.includes(CANARY) && run.body.includes(CANARY_EMAIL), "the visitor gets their text back");
    const upstream = run.sinks["model upstream (the demo key's provider)"] ?? [];
    assert.ok(upstream.some((body) => body.includes(CANARY)), "the model saw the text ...");
    assert.ok(!upstream.some((body) => body.includes(CANARY_EMAIL)), "... but not the e-mail address");
    assert.equal(run.sinks.langfuse?.length, 1, "the run was traced");
    const trace = JSON.parse(run.sinks.langfuse?.[0] ?? "{}") as { batch: { body: Record<string, unknown> }[] };
    const body = trace.batch[0]?.body ?? {};
    assert.equal(body.input, undefined);
    assert.equal(body.output, undefined);
    assert.deepEqual(Object.keys(body.metadata as object).sort(), [
      "backend",
      "cost_usd",
      "entity_counts",
      "input_length",
      "input_tokens",
      "latency_ms",
      "output_tokens",
      "scenario",
    ]);
    assert.equal((body.metadata as { input_length: number }).input_length, Array.from(TEXT).length);
    assert.ok((run.sinks.console ?? []).length > 0, "the Worker did log");
    assertNoVisitorText(run, { allowUpstream: true });
  });

  it("when the PII service cannot be reached", async () => {
    const run = await runScenarioC({ piiDown: true });
    assert.equal(run.status, 503);
    assert.ok(!FRAGMENTS.some((fragment) => run.body.includes(fragment)), run.body);
    assertNoVisitorText(run, { allowUpstream: false });
  });

  it("when the model answers with an error that quotes the request", async () => {
    const run = await runScenarioC({
      upstream: (body) =>
        Response.json(
          { type: "error", error: { type: "invalid_request_error", message: `bad request: ${JSON.stringify(body.messages)}` } },
          { status: 400 },
        ),
    });
    assert.equal(run.status, 502);
    assert.ok(!FRAGMENTS.some((fragment) => run.body.includes(fragment)), run.body);
    assertNoVisitorText(run, { allowUpstream: true });
  });

  it("when the daily budget runs out, and when the kill switch trips, during the call", async () => {
    const budget = await runScenarioC({}, async (demo) => {
      // The API still saw budget left; by the time the model handler asks, it is gone.
      demo.gate.recordSpend(1, T0);
      demo.deps.gate.spendAllowed = async () => true;
    });
    assert.equal(budget.status, 429);
    assert.equal(budget.sinks["model upstream (the demo key's provider)"]?.length, 0);
    assertNoVisitorText(budget, { allowUpstream: false });

    const stopped = await runScenarioC({}, async (demo) => {
      const original = demo.flags.get.bind(demo.flags);
      let reads = 0;
      // The API reads the switch off; the model handler then reads it on.
      demo.flags.get = async (key) => (++reads > 1 ? "on" : await original(key));
      await demo.flags.put(KILL_SWITCH_KEY, "off");
    });
    assert.equal(stopped.status, 503);
    assert.ok(!FRAGMENTS.some((fragment) => stopped.body.includes(fragment)), stopped.body);
    assertNoVisitorText(stopped, { allowUpstream: false });
  });
});
