// Traces of the live demo's runs in Langfuse Cloud, project `amp-live-demo` (spec user
// story 72): full traces for scenarios (a), (b) and (d), whose inputs are fixed scripts and
// whose model calls carry no visitor text; for scenario (c) metadata only (entity counts,
// input length, latency, cost), never the visitor's text or what the model made of it.
//
// Sent with Langfuse's batch ingestion API (`POST /api/public/ingestion`) and plain fetch:
// no SDK in the Worker. Without the Langfuse keys tracing is off and the page says so; a
// failed send is logged by status only and never fails a run. Pure: the node tests check
// it with a fake fetch.

import type { Usage } from "./cost.ts";
import type { Fetch } from "./turnstile.ts";

export interface TraceConfig {
  host?: string | undefined;
  publicKey?: string | undefined;
  secretKey?: string | undefined;
}

export interface Tracer {
  readonly enabled: boolean;
  /** A run's trace (created or updated by id). */
  trace(trace: TraceRecord): Promise<void>;
  /** One model call inside a trace. */
  generation(generation: GenerationRecord): Promise<void>;
}

export interface TraceRecord {
  id: string;
  name: string;
  timestamp: Date;
  input?: unknown;
  output?: unknown;
  metadata: Record<string, unknown>;
  tags?: string[];
}

export interface GenerationRecord {
  id: string;
  traceId: string;
  name: string;
  model: string;
  startTime: Date;
  endTime: Date;
  input?: unknown;
  output?: unknown;
  usage: Usage;
  costUsd: number;
  metadata: Record<string, unknown>;
}

/** Scenario (c)'s trace: what it may hold, and nothing else. */
export interface MetadataOnlyTrace {
  id: string;
  timestamp: Date;
  inputLength: number;
  entityCounts: Record<string, number>;
  latencyMs: number;
  costUsd: number;
  usage: Usage;
}

export const DISABLED: Tracer = {
  enabled: false,
  trace: async () => undefined,
  generation: async () => undefined,
};

export function tracerFrom(config: TraceConfig, fetcher: Fetch): Tracer {
  const { host, publicKey, secretKey } = config;
  if (!host || !publicKey || !secretKey) return DISABLED;
  const endpoint = `${host.replace(/\/$/, "")}/api/public/ingestion`;
  const authorization = `Basic ${btoa(`${publicKey}:${secretKey}`)}`;
  const send = async (type: string, body: Record<string, unknown>): Promise<void> => {
    const event = { id: crypto.randomUUID(), timestamp: new Date().toISOString(), type, body };
    try {
      const answer = await fetcher(
        new Request(endpoint, {
          method: "POST",
          headers: { authorization, "content-type": "application/json" },
          body: JSON.stringify({ batch: [event] }),
        }),
      );
      if (answer.status >= 300 && answer.status !== 207) {
        console.warn({ event: "amp-demo.trace.refused", status: answer.status, type });
      }
    } catch {
      console.warn({ event: "amp-demo.trace.failed", type });
    }
  };
  return {
    enabled: true,
    trace: (trace) =>
      send("trace-create", {
        id: trace.id,
        name: trace.name,
        timestamp: trace.timestamp.toISOString(),
        ...(trace.input === undefined ? {} : { input: trace.input }),
        ...(trace.output === undefined ? {} : { output: trace.output }),
        metadata: trace.metadata,
        tags: trace.tags ?? [],
      }),
    generation: (generation) =>
      send("generation-create", {
        id: generation.id,
        traceId: generation.traceId,
        name: generation.name,
        model: generation.model,
        startTime: generation.startTime.toISOString(),
        endTime: generation.endTime.toISOString(),
        ...(generation.input === undefined ? {} : { input: generation.input }),
        ...(generation.output === undefined ? {} : { output: generation.output }),
        usageDetails: usageDetails(generation.usage),
        costDetails: { total: generation.costUsd },
        metadata: generation.metadata,
      }),
  };
}

function usageDetails(usage: Usage): Record<string, number> {
  return {
    input: usage.inputTokens,
    output: usage.outputTokens,
    cache_creation_input_tokens: usage.cacheCreationInputTokens,
    cache_read_input_tokens: usage.cacheReadInputTokens,
  };
}

/**
 * Scenario (c)'s trace. Built from numbers alone: the type has no field for text, and
 * entity types are checked against the PII service's grammar, so no visitor text can
 * reach Langfuse through it.
 */
export async function traceMetadataOnly(tracer: Tracer, record: MetadataOnlyTrace): Promise<void> {
  const entityCounts: Record<string, number> = {};
  for (const [entityType, count] of Object.entries(record.entityCounts)) {
    if (/^[A-Z][A-Z_]{0,39}$/.test(entityType) && Number.isInteger(count)) entityCounts[entityType] = count;
  }
  await tracer.trace({
    id: record.id,
    name: "pii-round-trip",
    timestamp: record.timestamp,
    metadata: {
      scenario: "pii-round-trip",
      input_length: record.inputLength,
      entity_counts: entityCounts,
      latency_ms: Math.round(record.latencyMs),
      cost_usd: record.costUsd,
      input_tokens: record.usage.inputTokens,
      output_tokens: record.usage.outputTokens,
      backend: "container",
    },
    tags: ["live-demo", "metadata-only"],
  });
}
