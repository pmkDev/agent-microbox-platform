// Scenario (c), the PII round trip (spec user story 67): the visitor's text, at most 500
// characters, goes through the PII service on Cloudflare Containers. In one PII session the
// Worker asks for the text as the model will see it (`/amp/v1/pseudonymize`, with the
// entity counts), then sends it as a Messages API call, which the PII service pseudonymizes,
// sends through the demo's model handler and re-identifies. The visitor sees all three.
//
// The text exists only in this request's memory and the PII container's (its mapping, in
// memory, until it expires after two idle minutes): it is never logged, stored, traced or
// put into an error (docs/live-demo.md; the canary test proves it). Pure: the node tests
// check it with a fake PII service.

import { DEMO_MODEL, type Usage, usageOf } from "./cost.ts";

export const MAX_VISITOR_TEXT = 500;
const MAX_OUTPUT_TOKENS = 300;
const SYSTEM = [
  "You answer a short message from a visitor of a public demo.",
  "Personal data in it has been replaced by placeholders such as [[PERSON_ab3cde]].",
  "Reply in at most two sentences, in the language of the message.",
  "Address people and refer to data by their placeholders, written exactly as given.",
].join(" ");

export type PiiFetch = (request: Request) => Promise<Response>;

export interface PiiAnswer {
  /** The text as the model saw it: pseudonyms in place of the personal data. */
  modelSaw: string;
  entityCounts: Record<string, number>;
  /** The model's answer, re-identified by the PII service. */
  answer: string;
  usage: Usage;
}

export type PiiFailure = "unavailable" | "refused" | "budget" | "stopped";

/** A failure of the round trip. Its message is a fixed code: never any of the text. */
export class PiiError extends Error {
  readonly code: PiiFailure;

  constructor(code: PiiFailure) {
    super(code);
    this.code = code;
  }
}

/** The visitor's text, or why it is refused (a fixed message). */
export function visitorText(value: unknown): { text: string } | { problem: string } {
  if (typeof value !== "string") return { problem: "the text is missing" };
  const text = value.trim();
  if (text.length === 0) return { problem: "the text is empty" };
  if (Array.from(text).length > MAX_VISITOR_TEXT) return { problem: `the text is longer than ${MAX_VISITOR_TEXT} characters` };
  if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(text)) return { problem: "the text holds control characters" };
  return { text };
}

export async function piiRoundTrip(text: string, session: string, token: string, fetcher: PiiFetch): Promise<PiiAnswer> {
  const headers = {
    authorization: `Bearer ${token}`,
    "x-amp-session": session,
    "anthropic-version": "2023-06-01",
    "content-type": "application/json",
  };
  const seen = await call(fetcher, "/amp/v1/pseudonymize", headers, { texts: [text] });
  const texts = seen.texts;
  const counts = seen.counts;
  if (!Array.isArray(texts) || typeof texts[0] !== "string" || typeof counts !== "object" || counts === null) {
    throw new PiiError("refused");
  }
  const answer = await call(fetcher, "/v1/messages", headers, {
    model: DEMO_MODEL,
    max_tokens: MAX_OUTPUT_TOKENS,
    thinking: { type: "disabled" },
    system: SYSTEM,
    messages: [{ role: "user", content: text }],
  });
  const content = Array.isArray(answer.content) ? (answer.content as unknown[]) : [];
  const reply = content
    .filter((block): block is { type: "text"; text: string } => {
      const record = block as { type?: unknown; text?: unknown };
      return record.type === "text" && typeof record.text === "string";
    })
    .map((block) => block.text)
    .join("");
  const entityCounts: Record<string, number> = {};
  for (const [entityType, count] of Object.entries(counts as Record<string, unknown>)) {
    if (typeof count === "number" && Number.isInteger(count)) entityCounts[entityType] = count;
  }
  return { modelSaw: texts[0], entityCounts, answer: reply, usage: usageOf(answer) };
}

async function call(fetcher: PiiFetch, path: string, headers: Record<string, string>, body: unknown): Promise<Record<string, unknown>> {
  let answer: Response;
  try {
    answer = await fetcher(new Request(`http://pii.internal${path}`, { method: "POST", headers, body: JSON.stringify(body) }));
  } catch {
    throw new PiiError("unavailable");
  }
  if (answer.status === 429) throw new PiiError("budget");
  if (answer.status === 503) throw new PiiError("stopped");
  if (answer.status !== 200) throw new PiiError(answer.status >= 500 ? "unavailable" : "refused");
  try {
    const parsed = (await answer.json()) as unknown;
    if (typeof parsed !== "object" || parsed === null) throw new PiiError("refused");
    return parsed as Record<string, unknown>;
  } catch {
    throw new PiiError("refused");
  }
}
