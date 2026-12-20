// The live demo's model handler: the key proxy's role (model.ts) plus the demo's budget
// (spec, Live demo). Every model call of the demo passes here, from a sandbox (scenario (d))
// or from the PII service's container (scenario (c)), and nowhere else holds the demo key.
// Before a call goes upstream:
//
//   - the kill switch is off;
//   - the day's spend is below the cap;
//   - the call names Claude Haiku 5.5, asks for at most MAX_OUTPUT_TOKENS, and uses no
//     server tool, MCP server or container, which are billed outside token usage.
//
// After the answer, its token usage is priced (cost.ts) and added to the day's spend; a
// streamed answer is counted as it streams. Pure: the node tests check it with fakes.

import { forwardToModel } from "../model.ts";
import { DEMO_MODEL, StreamUsage, type Usage, costUsd, usageOf } from "./cost.ts";
import type { Fetch } from "./turnstile.ts";

export const MAX_OUTPUT_TOKENS = 1024;
const MESSAGES_PATH = "/v1/messages";

export interface ModelCall {
  path: string;
  status: number;
  /** The request body as the sandbox sent it, after the checks. */
  request: Record<string, unknown>;
  /** The JSON answer; null for a streamed one. */
  response: unknown;
  usage: Usage;
  costUsd: number;
  startedAt: number;
  endedAt: number;
}

export interface MeterDeps {
  upstream: string;
  credential: string;
  killSwitchOn(): Promise<boolean>;
  spendAllowed(): Promise<boolean>;
  /** Adds a call's cost to the day's spend (and trips the kill switch when due). */
  recordSpend(usd: number): Promise<void>;
  fetch: Fetch;
  /** After every answered call: for a full trace (scenario (d)); absent for (c). */
  observe?: ((call: ModelCall) => Promise<void>) | undefined;
  /** Right before a call goes upstream: the sandbox's `egress_allowed` event. */
  onForward?: (() => Promise<void>) | undefined;
  /** Keeps work alive after the answer went out: the counting of a streamed answer. */
  waitUntil(promise: Promise<unknown>): void;
  now(): number;
}

export async function meteredForward(request: Request, deps: MeterDeps): Promise<Response> {
  const forward = await forwardToModel(request, deps.upstream, deps.credential);
  if ("refusal" in forward) return forward.refusal;
  const path = new URL(request.url).pathname;
  let body: unknown;
  try {
    body = JSON.parse(await forward.request.clone().text());
  } catch {
    return refuse(400, "invalid_request_error", "the body is not JSON");
  }
  const problem = demoPolicy(path, body);
  if (problem !== null) return refuse(403, "permission_error", problem);
  if (await deps.killSwitchOn()) {
    return refuse(503, "api_error", "the live demo is stopped (kill switch); no model calls until its operator turns it back on");
  }
  if (!(await deps.spendAllowed())) {
    return refuse(429, "rate_limit_error", "the live demo's daily model budget is used up; it resets at 00:00 UTC");
  }
  await deps.onForward?.();
  const startedAt = deps.now();
  const answer = await deps.fetch(forward.request);
  const record = async (usage: Usage, response: unknown): Promise<void> => {
    const cost = path === MESSAGES_PATH ? costUsd(usage) : 0;
    if (cost > 0) await deps.recordSpend(cost);
    await deps.observe?.({
      path,
      status: answer.status,
      request: body as Record<string, unknown>,
      response,
      usage,
      costUsd: cost,
      startedAt,
      endedAt: deps.now(),
    });
  };
  const streamed = (answer.headers.get("content-type") ?? "").startsWith("text/event-stream");
  if (streamed && answer.body !== null) {
    // One branch to the sandbox, one counted here, so a sandbox that stops reading early
    // does not stop the count.
    const [toSandbox, toCount] = answer.body.tee();
    deps.waitUntil(count(toCount).then((usage) => record(usage, null)).catch(() => undefined));
    return new Response(toSandbox, { status: answer.status, statusText: answer.statusText, headers: answer.headers });
  }
  const text = await answer.text();
  let parsed: unknown = null;
  try {
    parsed = JSON.parse(text);
  } catch {
    parsed = null;
  }
  await record(usageOf(parsed), parsed);
  return new Response(text, { status: answer.status, statusText: answer.statusText, headers: answer.headers });
}

async function count(stream: ReadableStream<Uint8Array>): Promise<Usage> {
  const usage = new StreamUsage();
  const reader = stream.getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return usage.usage;
    usage.push(value);
  }
}

/** Why the demo refuses this call, or null. */
export function demoPolicy(path: string, body: unknown): string | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) return "the body must be a JSON object";
  const fields = body as Record<string, unknown>;
  if (fields.model !== DEMO_MODEL) return `the live demo allows only the model ${DEMO_MODEL}`;
  if (path === MESSAGES_PATH) {
    const maxTokens = fields.max_tokens;
    if (!Number.isInteger(maxTokens) || (maxTokens as number) < 1 || (maxTokens as number) > MAX_OUTPUT_TOKENS) {
      return `max_tokens must be an integer from 1 to ${MAX_OUTPUT_TOKENS} in the live demo`;
    }
  }
  for (const billed of ["mcp_servers", "container"]) {
    if (billed in fields) return `the live demo does not allow ${billed}`;
  }
  const tools = fields.tools;
  if (tools !== undefined) {
    if (!Array.isArray(tools)) return "tools must be a list";
    for (const tool of tools as unknown[]) {
      const type = typeof tool === "object" && tool !== null ? (tool as { type?: unknown }).type : undefined;
      if (type !== undefined && type !== "custom") return "the live demo allows only custom tools, no server tools";
    }
  }
  return null;
}

function refuse(status: number, type: string, message: string): Response {
  return new Response(JSON.stringify({ type: "error", error: { type, message } }), {
    status,
    headers: { "content-type": "application/json" },
  });
}
