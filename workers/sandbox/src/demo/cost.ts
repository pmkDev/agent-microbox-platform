// What a model call costs, from the usage the Messages API reports (spec, Live demo: "a $1
// daily spend cap computed from token usage"). Pure: the node tests check it directly.
//
// The demo allows one model, Claude Haiku 5.5 (spec, Live demo), so one price table. The
// prices are Anthropic's list prices per million tokens for prompts up to 100K tokens, and
// the long-context prices beyond. The cache prices are not in the table this was written
// from, so cache writes are charged at twice and cache reads at once the input price: both
// are above any cache price Anthropic has published relative to input, so the cap errs on
// the side of stopping early (docs/live-demo.md, Budget).

export const DEMO_MODEL = "claude-haiku-5-5";

/** USD per million tokens. */
interface Prices {
  input: number;
  output: number;
}

const STANDARD: Prices = { input: 0.1, output: 0.5 };
const LONG_CONTEXT: Prices = { input: 0.5, output: 2.5 };
const LONG_CONTEXT_FROM_TOKENS = 100_000;
const CACHE_WRITE_FACTOR = 2;
const CACHE_READ_FACTOR = 1;

export interface Usage {
  inputTokens: number;
  outputTokens: number;
  cacheCreationInputTokens: number;
  cacheReadInputTokens: number;
}

export const NO_USAGE: Usage = { inputTokens: 0, outputTokens: 0, cacheCreationInputTokens: 0, cacheReadInputTokens: 0 };

/** The cost in USD of one call with this usage. */
export function costUsd(usage: Usage): number {
  const prompt = usage.inputTokens + usage.cacheCreationInputTokens + usage.cacheReadInputTokens;
  const prices = prompt > LONG_CONTEXT_FROM_TOKENS ? LONG_CONTEXT : STANDARD;
  const inputEquivalent =
    usage.inputTokens + usage.cacheCreationInputTokens * CACHE_WRITE_FACTOR + usage.cacheReadInputTokens * CACHE_READ_FACTOR;
  return (inputEquivalent * prices.input + usage.outputTokens * prices.output) / 1_000_000;
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

/** The usage of a JSON Messages API answer (or of `message_start`'s message). */
export function usageOf(message: unknown): Usage {
  if (typeof message !== "object" || message === null) return NO_USAGE;
  const usage = (message as { usage?: unknown }).usage;
  if (typeof usage !== "object" || usage === null) return NO_USAGE;
  const fields = usage as Record<string, unknown>;
  return {
    inputTokens: count(fields.input_tokens),
    outputTokens: count(fields.output_tokens),
    cacheCreationInputTokens: count(fields.cache_creation_input_tokens),
    cacheReadInputTokens: count(fields.cache_read_input_tokens),
  };
}

/**
 * Collects the usage of a streamed answer from its SSE events as they pass: the input
 * from `message_start`, the output from the last `message_delta` (its count is
 * cumulative). Feed it every chunk, then read `usage`.
 */
export class StreamUsage {
  #buffer = "";
  #usage: Usage = NO_USAGE;
  readonly #decoder = new TextDecoder();

  push(chunk: Uint8Array): void {
    this.#buffer += this.#decoder.decode(chunk, { stream: true });
    let end = this.#buffer.indexOf("\n");
    while (end >= 0) {
      this.#line(this.#buffer.slice(0, end).replace(/\r$/, ""));
      this.#buffer = this.#buffer.slice(end + 1);
      end = this.#buffer.indexOf("\n");
    }
  }

  get usage(): Usage {
    if (this.#buffer.length > 0) {
      this.#line(this.#buffer);
      this.#buffer = "";
    }
    return this.#usage;
  }

  #line(line: string): void {
    if (!line.startsWith("data:")) return;
    let event: unknown;
    try {
      event = JSON.parse(line.slice(5).trim());
    } catch {
      return;
    }
    if (typeof event !== "object" || event === null) return;
    const record = event as { type?: unknown; message?: unknown };
    if (record.type === "message_start") {
      this.#usage = usageOf(record.message);
    } else if (record.type === "message_delta") {
      const delta = usageOf(event);
      this.#usage = {
        inputTokens: Math.max(this.#usage.inputTokens, delta.inputTokens),
        outputTokens: Math.max(this.#usage.outputTokens, delta.outputTokens),
        cacheCreationInputTokens: Math.max(this.#usage.cacheCreationInputTokens, delta.cacheCreationInputTokens),
        cacheReadInputTokens: Math.max(this.#usage.cacheReadInputTokens, delta.cacheReadInputTokens),
      };
    }
  }
}
