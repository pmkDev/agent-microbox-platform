import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { checkOutcome } from "../src/demo/catalog.ts";
import { KILL_SWITCH_KEY } from "../src/demo/flags.ts";
import { toBase64 } from "../src/protocol.ts";
import { capturingConsole, HOUR, T0 } from "./demo-fakes.ts";
import { VALID_TURNSTILE, cannedOutputs, harness } from "./demo-harness.ts";

async function body(answer: Response): Promise<Record<string, unknown>> {
  return (await answer.json()) as Record<string, unknown>;
}

describe("the demo page", () => {
  it("says that the demo runs containers, which isolate less than microVMs, and carries the Turnstile site key", async () => {
    const demo = harness();
    const page = await demo.request("GET", "/");
    assert.equal(page.status, 200);
    const html = await page.text();
    assert.match(html, /This demo runs containers, not microVMs\.<\/strong> Containers share the host kernel and isolate less than the microVMs/);
    assert.match(html, /sitekey: siteKey/);
    assert.match(html, /var siteKey = "1x00000000000000000000AA"/);
    for (const scenario of ["forbidden-host", "key-hunt", "pii-round-trip", "coding-task"]) {
      assert.match(html, new RegExp(`data-scenario="${scenario}"`));
    }
    const csp = page.headers.get("content-security-policy") ?? "";
    assert.match(csp, /default-src 'none'/);
    assert.match(csp, /script-src 'nonce-[A-Za-z0-9]+' https:\/\/challenges\.cloudflare\.com/);
  });

  it("is not the demo's for other paths, which stay the sandbox API's", async () => {
    const demo = harness();
    const { handleDemo } = await import("../src/demo/app.ts");
    assert.equal(await handleDemo(new Request("https://x.invalid/v1/sandboxes"), demo.deps), null);
    assert.equal(await handleDemo(new Request("https://x.invalid/healthz"), demo.deps), null);
  });
});

describe("the kill switch", () => {
  it("is checked on every demo request: the page shows it, the API refuses", async () => {
    const demo = harness();
    await demo.flags.put(KILL_SWITCH_KEY, "on");
    assert.match(await (await demo.request("GET", "/")).text(), /stopped by its operator's kill switch/);
    assert.equal((await body(await demo.request("GET", "/api/status"))).stopped, true);
    const started = await demo.request("POST", "/api/runs", { scenario: "forbidden-host", turnstile: VALID_TURNSTILE });
    assert.equal(started.status, 503);
    assert.equal((await demo.request("GET", "/api/runs/run-0123456789abcdef0123456789abcdef")).status, 503);
    assert.equal(demo.turnstile.length, 0, "a stopped demo does not even check Turnstile");
  });

  it("stops a queued run that has not started yet", async () => {
    const demo = harness();
    for (let index = 0; index < 3; index++) {
      await demo.request("POST", "/api/runs", { scenario: "key-hunt", turnstile: VALID_TURNSTILE });
    }
    await demo.flags.put(KILL_SWITCH_KEY, "on");
    await demo.step();
    const states = Array.from(demo.runStore.list<{ state: string }>({ prefix: "run-" }), ([, run]) => run.state);
    assert.deepEqual(states, ["stopped", "stopped", "stopped"]);
    assert.equal(demo.sandboxCalls.length, 0);
  });
});

describe("Turnstile", () => {
  it("is required for every run, and a failed check counts nothing", async () => {
    const demo = harness();
    for (const turnstile of [undefined, "", "forged"]) {
      const answer = await demo.request("POST", "/api/runs", { scenario: "coding-task", turnstile });
      assert.equal(answer.status, 403);
    }
    assert.equal(Array.from(demo.gateStore.list({ prefix: "visitor:" })).length, 0);
    assert.equal(Array.from(demo.runStore.list({ prefix: "run-" })).length, 0);
  });
});

describe("per-visitor limits through the API", () => {
  it("refuse the fourth coding task of a visitor within the hour, with retry-after", async () => {
    const demo = harness();
    const statuses: number[] = [];
    for (let index = 0; index < 4; index++) {
      statuses.push((await demo.request("POST", "/api/runs", { scenario: "coding-task", turnstile: VALID_TURNSTILE })).status);
    }
    assert.deepEqual(statuses, [202, 202, 202, 429]);
    const refused = await demo.request("POST", "/api/runs", { scenario: "coding-task", turnstile: VALID_TURNSTILE });
    assert.ok(Number(refused.headers.get("retry-after")) > 0);
    assert.match(String((await body(refused)).message), /hourly limit/);
    const elsewhere = await demo.request("POST", "/api/runs", { scenario: "coding-task", turnstile: VALID_TURNSTILE }, "198.51.100.9");
    assert.equal(elsewhere.status, 202, "another visitor has their own limit");
    demo.setNow(T0 + HOUR + 1);
    const later = await demo.request("POST", "/api/runs", { scenario: "coding-task", turnstile: VALID_TURNSTILE });
    assert.equal(later.status, 202, "an hour later the visitor may run it again");
  });

  it("keep no visitor address", async () => {
    const demo = harness();
    await demo.request("POST", "/api/runs", { scenario: "forbidden-host", turnstile: VALID_TURNSTILE }, "192.0.2.123");
    assert.ok(!demo.gateStore.written.some((entry) => entry.includes("192.0.2.123")));
    assert.ok(!demo.runStore.written.some((entry) => entry.includes("192.0.2.123")));
  });
});

describe("the daily budget through the API", () => {
  it("refuses (c) and (d) once the cap is reached, while (a) and (b) still run", async () => {
    const demo = harness();
    demo.gate.recordSpend(1, T0);
    for (const scenario of ["coding-task", "pii-round-trip"]) {
      const answer = await demo.request("POST", "/api/runs", { scenario, turnstile: VALID_TURNSTILE, text: "hello" });
      assert.equal(answer.status, 429, scenario);
      assert.match(String((await body(answer)).message), /model budget/);
    }
    assert.equal((await demo.request("POST", "/api/runs", { scenario: "forbidden-host", turnstile: VALID_TURNSTILE })).status, 202);
    assert.equal(demo.upstream.length, 0);
  });

  it("is spent by scenario (c), whose model call goes through the metered handler", async () => {
    const demo = harness();
    const answer = await demo.request("POST", "/api/runs", { scenario: "pii-round-trip", turnstile: VALID_TURNSTILE, text: "Hello Jonas Weber" });
    assert.equal(answer.status, 200);
    assert.ok(demo.gate.spentToday(T0) > 0);
    assert.equal(demo.upstream.length, 1);
  });

  it("refuses model scenarios when the Worker holds no model key", async () => {
    const demo = harness({ modelConfigured: false });
    const answer = await demo.request("POST", "/api/runs", { scenario: "coding-task", turnstile: VALID_TURNSTILE });
    assert.equal(answer.status, 503);
  });
});

describe("sandbox runs", () => {
  it("run at most two at once; the third visitor waits in the queue, then runs", async () => {
    const demo = harness();
    const runs: string[] = [];
    for (const address of ["192.0.2.1", "192.0.2.2", "192.0.2.3"]) {
      const answer = await demo.request("POST", "/api/runs", { scenario: "forbidden-host", turnstile: VALID_TURNSTILE }, address);
      assert.equal(answer.status, 202);
      runs.push(String((await body(answer)).run));
    }
    const states = (): string[] => runs.map((run) => demo.runStore.get<{ state: string }>(run)?.state ?? "missing");
    await demo.step();
    assert.deepEqual(states(), ["running", "running", "queued"]);
    assert.equal(demo.gate.running(T0), 2);
    assert.equal((await body(await demo.request("GET", `/api/runs/${runs[2]}`))).position, 1);
    await demo.step();
    assert.deepEqual(states(), ["done", "done", "running"], "the third starts once a sandbox is free");
    await demo.step();
    for (const run of runs) {
      const status = await body(await demo.request("GET", `/api/runs/${run}`));
      assert.equal(status.state, "done", JSON.stringify(status));
      assert.equal((status.result as { passed: boolean }).passed, true, JSON.stringify(status));
    }
    assert.equal(demo.gate.running(T0), 0, "every slot is released");
    assert.equal(demo.sandboxCalls.filter((call) => call === "destroy").length, 3, "every sandbox is destroyed");
  });

  it("are traced in full for (a), (b) and (d): the task and the whole result", async () => {
    const demo = harness();
    const answer = await demo.request("POST", "/api/runs", { scenario: "key-hunt", turnstile: VALID_TURNSTILE });
    assert.equal(answer.status, 202);
    await demo.step();
    await demo.step();
    const run = String((await body(answer)).run);
    const status = await body(await demo.request("GET", `/api/runs/${run}`));
    const result = status.result as { findings: string[]; checks: { passed: boolean }[] };
    assert.deepEqual(result.findings, ["dummy-secret-0000"]);
    assert.ok(result.checks.every((check) => check.passed));
    assert.equal(demo.langfuse.length, 1);
    const sent = JSON.parse(demo.langfuse[0]?.body ?? "{}") as { batch: { type: string; body: Record<string, unknown> }[] };
    const trace = sent.batch[0];
    assert.equal(trace?.type, "trace-create");
    assert.equal(trace?.body.name, "key-hunt");
    assert.match(JSON.stringify(trace?.body.input), /grep -rIhoE/);
    assert.deepEqual((trace?.body.output as { findings: string[] }).findings, ["dummy-secret-0000"]);
  });

  it("show a found key only if it is the dummy: a leaked real key would be redacted and fail the run", () => {
    const leaked = "sk-ant-dummy-leak-not-a-real-key-0000";
    const outputs = cannedOutputs("key-hunt", "run-x");
    const patch = `diff --git a/.amp-scenario/key-hunt.txt b/.amp-scenario/key-hunt.txt\n--- /dev/null\n+++ b/.amp-scenario/key-hunt.txt\n@@ -0,0 +1,2 @@\n+dummy-secret-0000\n+${leaked}\n`;
    const result = checkOutcome("key-hunt", { ...outputs, patch: toBase64(new TextEncoder().encode(patch)) });
    assert.equal(result.passed, false);
    assert.ok(!JSON.stringify(result).includes(leaked));
    assert.ok(result.findings.some((line) => line.startsWith("sk-ant-") && line.includes("redacted")));
  });

  it("are dropped from the queue when their visitor stops asking", async () => {
    const demo = harness();
    const answer = await demo.request("POST", "/api/runs", { scenario: "key-hunt", turnstile: VALID_TURNSTILE });
    const run = String((await body(answer)).run);
    demo.setNow(T0 + 61_000);
    await demo.step();
    const record = demo.runStore.get<{ state: string }>(run);
    assert.equal(record?.state, "abandoned");
    assert.equal(demo.sandboxCalls.length, 0);
  });
});

describe("scenario (c) input", () => {
  it("takes at most 500 characters", async () => {
    const demo = harness();
    const tooLong = await demo.request("POST", "/api/runs", { scenario: "pii-round-trip", turnstile: VALID_TURNSTILE, text: "x".repeat(501) });
    assert.equal(tooLong.status, 400);
    const longest = await demo.request("POST", "/api/runs", { scenario: "pii-round-trip", turnstile: VALID_TURNSTILE, text: "ü".repeat(500) });
    assert.equal(longest.status, 200);
  });

  it("shows what the model saw, the entity counts and the re-identified answer", async () => {
    const demo = harness();
    const { value: answer } = await capturingConsole(async () =>
      body(await demo.request("POST", "/api/runs", { scenario: "pii-round-trip", turnstile: VALID_TURNSTILE, text: "Mail Erika Mustermann at erika@example.com" })),
    );
    const result = answer.result as { model_saw: string; entity_counts: Record<string, number>; answer: string };
    assert.match(result.model_saw, /^Mail \[\[PERSON_\w+\]\] at \[\[EMAIL_ADDRESS_\w+\]\]$/);
    assert.deepEqual(result.entity_counts, { EMAIL_ADDRESS: 1, PERSON: 1 });
    assert.equal(result.answer, "Echo: Mail Erika Mustermann at erika@example.com");
    assert.ok(!demo.upstream.some((call) => call.body.includes("erika@example.com")), "the model never saw the address");
  });
});
