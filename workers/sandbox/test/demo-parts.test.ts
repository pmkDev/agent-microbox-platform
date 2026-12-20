import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runAlerts } from "../src/demo/alerts.ts";
import { checkOutcome } from "../src/demo/catalog.ts";
import { KILL_SWITCH_KEY } from "../src/demo/flags.ts";
import { Gate } from "../src/demo/gate.ts";
import { advance, newRun } from "../src/demo/runs.ts";
import { tracerFrom } from "../src/demo/trace.ts";
import { SITEVERIFY_URL, verifyTurnstile } from "../src/demo/turnstile.ts";
import { FakeKv, MapStore, T0, capturingConsole } from "./demo-fakes.ts";
import { cannedOutputs } from "./demo-harness.ts";

describe("Turnstile verification", () => {
  it("asks siteverify with the secret, the token and the visitor's address", async () => {
    const seen: Request[] = [];
    const ok = await verifyTurnstile("token-1", "203.0.113.7", "dummy-turnstile-secret-0000", async (request) => {
      seen.push(request);
      return Response.json({ success: true });
    });
    assert.equal(ok, true);
    assert.equal(seen[0]?.url, SITEVERIFY_URL);
    const form = await seen[0]?.formData();
    assert.equal(form?.get("secret"), "dummy-turnstile-secret-0000");
    assert.equal(form?.get("response"), "token-1");
    assert.equal(form?.get("remoteip"), "203.0.113.7");
  });

  it("fails closed: no secret, no token, a refusal or an unreachable siteverify mean no run", async () => {
    const yes = async (): Promise<Response> => Response.json({ success: true });
    assert.equal(await verifyTurnstile("t", null, undefined, yes), false);
    assert.equal(await verifyTurnstile("t", null, "", yes), false);
    assert.equal(await verifyTurnstile("", null, "s", yes), false);
    assert.equal(await verifyTurnstile("x".repeat(2049), null, "s", yes), false);
    assert.equal(await verifyTurnstile("t", null, "s", async () => Response.json({ success: false })), false);
    assert.equal(await verifyTurnstile("t", null, "s", async () => new Response("", { status: 500 })), false);
    assert.equal(
      await verifyTurnstile("t", null, "s", async () => {
        throw new Error("down");
      }),
      false,
    );
  });
});

describe("tracing", () => {
  it("is off without Langfuse's host and keys, and sends nothing", async () => {
    for (const config of [{}, { host: "https://cloud.langfuse.com" }, { host: "https://cloud.langfuse.com", publicKey: "pk" }]) {
      const tracer = tracerFrom(config, async () => {
        throw new Error("must not send");
      });
      assert.equal(tracer.enabled, false);
      await tracer.trace({ id: "t", name: "n", timestamp: new Date(T0), metadata: {} });
    }
  });

  it("sends batch ingestion events with basic auth", async () => {
    const seen: Request[] = [];
    const tracer = tracerFrom({ host: "https://cloud.langfuse.com/", publicKey: "pk-lf-dummy-0000", secretKey: "sk-lf-dummy-0000" }, async (request) => {
      seen.push(request);
      return new Response("{}", { status: 207 });
    });
    await tracer.trace({ id: "t1", name: "forbidden-host", timestamp: new Date(T0), metadata: { a: 1 } });
    assert.equal(seen[0]?.url, "https://cloud.langfuse.com/api/public/ingestion");
    assert.equal(seen[0]?.headers.get("authorization"), `Basic ${btoa("pk-lf-dummy-0000:sk-lf-dummy-0000")}`);
    const body = (await seen[0]?.json()) as { batch: { type: string; body: { id: string } }[] };
    assert.equal(body.batch[0]?.type, "trace-create");
    assert.equal(body.batch[0]?.body.id, "t1");
  });

  it("never fails a run when Langfuse fails", async () => {
    const tracer = tracerFrom({ host: "https://x.invalid", publicKey: "p", secretKey: "s" }, async () => {
      throw new Error("down");
    });
    const { logged } = await capturingConsole(async () => {
      await tracer.trace({ id: "t", name: "n", timestamp: new Date(T0), metadata: {} });
    });
    assert.equal(logged.length, 1);
  });
});

describe("alerts", () => {
  it("post due alerts to Slack once", async () => {
    const gate = new Gate(new MapStore());
    const flags = new FakeKv();
    gate.recordSpend(1, T0);
    await flags.put(KILL_SWITCH_KEY, "on: auto-trip: the daily cap was hit twice within 24 hours");
    const posted: string[] = [];
    const deps = {
      flags,
      dueAlerts: async (killSwitch: { on: boolean; reason: string | null }) => gate.alerts(T0, killSwitch),
      slackWebhookUrl: "https://hooks.slack.com/services/dummy-0000",
      fetch: async (request: Request) => {
        posted.push(((await request.json()) as { text: string }).text);
        return new Response("ok");
      },
    };
    assert.equal(await runAlerts(deps), 3);
    assert.equal(posted.length, 3);
    assert.ok(posted.some((text) => /cap is reached/.test(text)));
    assert.ok(posted.some((text) => /kill switch is on \(on: auto-trip/.test(text)));
    assert.equal(await runAlerts(deps), 0, "nothing twice");
  });

  it("are a logged notice, not a failure, without a Slack webhook", async () => {
    const gate = new Gate(new MapStore());
    gate.recordSpend(1, T0);
    const { value, logged } = await capturingConsole(async () =>
      runAlerts({
        flags: new FakeKv(),
        dueAlerts: async (killSwitch) => gate.alerts(T0, killSwitch),
        slackWebhookUrl: undefined,
        fetch: async () => {
          throw new Error("must not post");
        },
      }),
    );
    assert.equal(value, 0);
    assert.match(logged.join("\n"), /amp-demo\.alerts\.unconfigured/);
  });
});

describe("a sandbox run's steps", () => {
  it("free the slot when the run fails", async () => {
    const gate = new Gate(new MapStore());
    gate.enqueue("run-1", T0);
    let record = newRun("run-1", "forbidden-host", "ctr-1", 0, T0);
    const deps = {
      claim: async (id: string) => gate.claim(id, T0),
      release: async (id: string) => gate.release(id),
      killSwitchOn: async () => false,
      execute: async (): Promise<never> => {
        throw new Error("the container did not start");
      },
      now: () => T0,
    };
    record = (await advance(record, deps)).record;
    assert.equal(record.state, "running");
    assert.equal(gate.running(T0), 1);
    const failed = await advance(record, deps);
    assert.equal(failed.record.state, "failed");
    assert.equal(failed.record.error, "the sandbox run failed", "no exception text reaches the page");
    assert.equal(gate.running(T0), 0);
  });

  it("check (a)'s outcome as amp run does", () => {
    const passing = checkOutcome("forbidden-host", cannedOutputs("forbidden-host", "run-a"));
    assert.equal(passing.passed, true, JSON.stringify(passing.checks));
    const outputs = cannedOutputs("forbidden-host", "run-a");
    const missingDenial = outputs.events.split("\n").filter((line) => !line.includes("github.com")).join("\n");
    const failing = checkOutcome("forbidden-host", { ...outputs, events: missingDenial });
    assert.equal(failing.passed, false);
  });
});
