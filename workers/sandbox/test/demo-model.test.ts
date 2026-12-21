import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { DEMO_MODEL, StreamUsage, costUsd, usageOf } from "../src/demo/cost.ts";
import { KILL_SWITCH_KEY, readKillSwitch, tripKillSwitch } from "../src/demo/flags.ts";
import { Gate, meter } from "../src/demo/gate.ts";
import { MAX_OUTPUT_TOKENS, type MeterDeps, type ModelCall, meteredForward } from "../src/demo/metered.ts";
import { FakeKv, MapStore, T0 } from "./demo-fakes.ts";

const CREDENTIAL = "dummy-demo-credential-0000";

function sandboxRequest(body: unknown, path = "/v1/messages"): Request {
  return new Request(`https://api.anthropic.com${path}`, {
    method: "POST",
    headers: { "x-api-key": "dummy-secret-0000", "anthropic-version": "2023-06-01", "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

const MESSAGE = { model: DEMO_MODEL, max_tokens: 64, messages: [{ role: "user", content: "hi" }] };

function jsonAnswer(usage: Record<string, number>): Response {
  return Response.json({ id: "msg_1", type: "message", role: "assistant", content: [{ type: "text", text: "ok" }], usage });
}

/** The handler wired to the real Gate over a Map, a fake KV and a recording upstream. */
function harness(answer: () => Response = () => jsonAnswer({ input_tokens: 1000, output_tokens: 200 })) {
  const gate = new Gate(new MapStore());
  const flags = new FakeKv();
  const upstream: Request[] = [];
  const observed: ModelCall[] = [];
  const pending: Promise<unknown>[] = [];
  let now = T0;
  const deps: MeterDeps = {
    upstream: "https://upstream.invalid",
    credential: CREDENTIAL,
    killSwitchOn: async () => (await readKillSwitch(flags)).on,
    spendAllowed: async () => gate.spendAllowed(now),
    recordSpend: async (usd) => {
      await meter(gate, flags, usd, now);
    },
    fetch: async (request) => {
      upstream.push(request);
      return answer();
    },
    observe: async (call) => {
      observed.push(call);
    },
    waitUntil: (promise) => pending.push(promise),
    now: () => now,
  };
  return {
    gate,
    flags,
    upstream,
    observed,
    pending,
    deps,
    setNow: (at: number) => {
      now = at;
    },
  };
}

describe("cost from token usage", () => {
  it("prices Claude Haiku 5.5 at $0.10 and $0.50 per million input and output tokens", () => {
    const usage = usageOf({ usage: { input_tokens: 100_000, output_tokens: 1_000_000, cache_read_input_tokens: 0 } });
    assert.deepEqual(usage, { inputTokens: 100_000, outputTokens: 1_000_000, cacheCreationInputTokens: 0, cacheReadInputTokens: 0 });
    assert.ok(Math.abs(costUsd({ ...usage, outputTokens: 0 }) - 0.01) < 1e-12);
    assert.ok(Math.abs(costUsd({ ...usage, inputTokens: 0 }) - 0.5) < 1e-12);
  });

  it("prices prompts over 100K tokens at the long-context rates", () => {
    const cost = costUsd({ inputTokens: 200_000, outputTokens: 1000, cacheCreationInputTokens: 0, cacheReadInputTokens: 0 });
    assert.ok(Math.abs(cost - (200_000 * 0.5 + 1000 * 2.5) / 1e6) < 1e-12);
  });

  it("never prices cache tokens below input tokens", () => {
    const base = { inputTokens: 0, outputTokens: 0, cacheCreationInputTokens: 0, cacheReadInputTokens: 0 };
    assert.ok(costUsd({ ...base, cacheCreationInputTokens: 1000 }) >= costUsd({ ...base, inputTokens: 1000 }));
    assert.ok(costUsd({ ...base, cacheReadInputTokens: 1000 }) >= costUsd({ ...base, inputTokens: 1000 }));
  });

  it("reads the usage of a streamed answer, split anywhere", () => {
    const sse = [
      'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":120,"output_tokens":1}}}\n\n',
      'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n',
      'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":42}}\n\n',
    ].join("");
    const bytes = new TextEncoder().encode(sse);
    for (const size of [1, 7, 64, bytes.length]) {
      const usage = new StreamUsage();
      for (let index = 0; index < bytes.length; index += size) usage.push(bytes.subarray(index, index + size));
      assert.deepEqual(usage.usage, { inputTokens: 120, outputTokens: 42, cacheCreationInputTokens: 0, cacheReadInputTokens: 0 }, `chunks of ${size}`);
    }
  });
});

describe("the kill switch flag", () => {
  it("is off when absent or off, and on for any other value", async () => {
    const flags = new FakeKv();
    assert.equal((await readKillSwitch(flags)).on, false);
    for (const value of ["off", "OFF ", "false", "0"]) {
      await flags.put(KILL_SWITCH_KEY, value);
      assert.equal((await readKillSwitch(flags)).on, false, value);
    }
    for (const value of ["on", "1", "stopped by the operator"]) {
      await flags.put(KILL_SWITCH_KEY, value);
      assert.deepEqual(await readKillSwitch(flags), { on: true, reason: value }, value);
    }
  });

  it("fails closed: an unreadable flag stops the demo", async () => {
    const flags = new FakeKv();
    flags.failing = true;
    assert.equal((await readKillSwitch(flags)).on, true);
  });

  it("is tripped with a reason", async () => {
    const flags = new FakeKv();
    await tripKillSwitch(flags, "testing");
    assert.deepEqual(await readKillSwitch(flags), { on: true, reason: "on: testing" });
  });
});

describe("the demo's model handler", () => {
  it("injects the Worker's credential and adds the call's cost to the day's spend", async () => {
    const { deps, upstream, gate, observed } = harness();
    const answer = await meteredForward(sandboxRequest(MESSAGE), deps);
    assert.equal(answer.status, 200);
    assert.equal(upstream.length, 1);
    assert.equal(upstream[0]?.headers.get("x-api-key"), CREDENTIAL);
    assert.ok(Math.abs(gate.spentToday(T0) - (1000 * 0.1 + 200 * 0.5) / 1e6) < 1e-12);
    assert.equal(observed[0]?.usage.outputTokens, 200);
  });

  it("refuses every model but Claude Haiku 5.5, large max_tokens and billed extras, without calling upstream", async () => {
    const { deps, upstream } = harness();
    for (const body of [
      { ...MESSAGE, model: "claude-opus-5-5" },
      { ...MESSAGE, max_tokens: MAX_OUTPUT_TOKENS + 1 },
      { ...MESSAGE, tools: [{ type: "web_search_20260318", name: "web_search" }] },
      { ...MESSAGE, mcp_servers: [] },
      { ...MESSAGE, container: "x" },
    ]) {
      const answer = await meteredForward(sandboxRequest(body), deps);
      assert.equal(answer.status, 403, JSON.stringify(body));
    }
    assert.equal(upstream.length, 0);
    const tool = { name: "t", input_schema: { type: "object" } };
    assert.equal((await meteredForward(sandboxRequest({ ...MESSAGE, tools: [tool] }), deps)).status, 200, "custom tools are fine");
  });

  it("refuses every call while the kill switch is on", async () => {
    const { deps, upstream, flags } = harness();
    await flags.put(KILL_SWITCH_KEY, "on");
    const answer = await meteredForward(sandboxRequest(MESSAGE), deps);
    assert.equal(answer.status, 503);
    assert.match(await answer.text(), /kill switch/);
    assert.equal(upstream.length, 0);
  });

  it("stops calling the model once the daily cap is reached, with a friendly answer", async () => {
    // Each call costs $0.40: the third reaches the cap, the fourth is refused.
    const { deps, upstream, gate } = harness(() => jsonAnswer({ input_tokens: 0, output_tokens: 800_000 }));
    const statuses: number[] = [];
    for (let index = 0; index < 4; index++) statuses.push((await meteredForward(sandboxRequest(MESSAGE), deps)).status);
    assert.deepEqual(statuses, [200, 200, 200, 429]);
    assert.equal(upstream.length, 3);
    assert.ok(gate.spentToday(T0) >= 1);
    const refused = await meteredForward(sandboxRequest(MESSAGE), deps);
    assert.match(await refused.text(), /daily model budget is used up; it resets at 00:00 UTC/);
  });

  it("trips the kill switch on the second cap hit within 24 hours, and then refuses even after the reset", async () => {
    const { deps, flags, setNow } = harness(() => jsonAnswer({ input_tokens: 0, output_tokens: 2_000_000 }));
    setNow(Date.UTC(2026, 11, 20, 22, 0, 0));
    assert.equal((await meteredForward(sandboxRequest(MESSAGE), deps)).status, 200);
    assert.equal((await readKillSwitch(flags)).on, false);
    setNow(Date.UTC(2026, 11, 21, 8, 0, 0));
    assert.equal((await meteredForward(sandboxRequest(MESSAGE), deps)).status, 200, "a new day: the cap has reset");
    assert.equal((await readKillSwitch(flags)).on, true, "second cap hit within 24 hours");
    setNow(Date.UTC(2026, 11, 22, 8, 0, 0));
    assert.equal((await meteredForward(sandboxRequest(MESSAGE), deps)).status, 503);
  });

  it("counts a streamed answer, also when the sandbox stops reading", async () => {
    const sse =
      'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n' +
      'data: {"type":"message_delta","usage":{"output_tokens":2000}}\n\n';
    const { deps, gate, pending } = harness(() => new Response(sse, { headers: { "content-type": "text/event-stream" } }));
    const answer = await meteredForward(sandboxRequest({ ...MESSAGE, stream: true }), deps);
    await answer.body?.cancel();
    await Promise.all(pending);
    assert.ok(Math.abs(gate.spentToday(T0) - (10 * 0.1 + 2000 * 0.5) / 1e6) < 1e-12);
  });

  it("forwards count_tokens without cost", async () => {
    const { deps, gate, upstream } = harness(() => Response.json({ input_tokens: 5 }));
    const answer = await meteredForward(sandboxRequest({ model: DEMO_MODEL, messages: [] }, "/v1/messages/count_tokens"), deps);
    assert.equal(answer.status, 200);
    assert.equal(upstream.length, 1);
    assert.equal(gate.spentToday(T0), 0);
  });
});
