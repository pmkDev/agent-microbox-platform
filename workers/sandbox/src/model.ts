// The model host's outbound handler. Pure: the node tests check it directly.
//
// - forwardToModel: the key proxy's role (the live demo on Cloudflare; spec, Components;
//   ADR-0003): it drops every credential the sandbox sends, injects the Worker's own and
//   forwards only the Messages API paths to the configured upstream.
// - forwardToPiiService: the forwarder's role (local lite mode; ADR-0002, ADR-0014): the
//   same checks, then the run id and the Worker's token for the PII service instead of a
//   credential, so a lite sandbox's model call takes the path of every other one: PII
//   service, key proxy, upstream.

export const MODEL_PATHS: ReadonlySet<string> = new Set(["/v1/messages", "/v1/messages/count_tokens"]);

// Whatever the sandbox sends that could carry or choose a credential, or name a session.
const DROPPED_HEADERS = [
  "authorization",
  "proxy-authorization",
  "x-api-key",
  "cookie",
  "anthropic-dangerous-direct-browser-access",
  "x-run-id",
  "x-amp-session",
  "x-amp-visitor",
];

export type Forward = { request: Request } | { refusal: Response };

/**
 * The request to send upstream for a request the sandbox made to the model host, or the
 * refusal to answer it with.
 */
export async function forwardToModel(request: Request, upstream: string, credential: string): Promise<Forward> {
  const hop = credential.length === 0 ? null : { "x-api-key": credential };
  return await forward(request, upstream, hop, "the Worker holds no model credential");
}

/**
 * The request to send to the PII service for a request the sandbox of run `runId` made to
 * the model host, or the refusal to answer it with. `runId` is null once the run is over.
 */
export async function forwardToPiiService(request: Request, piiService: string, token: string, runId: string | null): Promise<Forward> {
  if (runId === null) return refuse(403, "the run is over");
  const hop = piiService.length === 0 || token.length === 0 ? null : { authorization: `Bearer ${token}`, "x-run-id": runId };
  return await forward(request, piiService, hop, "the Worker has no PII service to forward to");
}

async function forward(request: Request, upstream: string, hop: Record<string, string> | null, missing: string): Promise<Forward> {
  const url = new URL(request.url);
  if (url.protocol !== "https:") {
    return refuse(403, "the model host is reachable only over HTTPS");
  }
  if (request.method !== "POST" || !MODEL_PATHS.has(url.pathname)) {
    return refuse(404, `${request.method} ${url.pathname} is not a Messages API path`);
  }
  if (hop === null) return refuse(500, missing);
  const target = new URL(upstream);
  target.pathname = `${target.pathname.replace(/\/$/, "")}${url.pathname}`;
  target.search = url.search;
  const headers = new Headers(request.headers);
  for (const name of DROPPED_HEADERS) headers.delete(name);
  headers.delete("host");
  for (const [name, value] of Object.entries(hop)) headers.set(name, value);
  // Buffered: Messages API bodies are small, and a buffered body needs no streaming
  // upload mode on either runtime.
  const body = await request.arrayBuffer();
  return { request: new Request(target, { method: "POST", headers, body }) };
}

function refuse(status: number, message: string): Forward {
  return {
    refusal: new Response(JSON.stringify({ type: "error", error: { type: "permission_error", message } }), {
      status,
      headers: { "content-type": "application/json" },
    }),
  };
}

/** The PII service's count of the PII values it detected in a forwarder's request. */
export const PII_DETECTIONS_HEADER = "x-amp-pii-detections";

/**
 * The PII service's answer without its detection count, which is AMP's run metadata and
 * never reaches the sandbox (as the forwarder strips it in full mode), and that count: a
 * non-negative integer, or null when the answer carries none or garbage.
 */
export function takePiiDetections(response: Response): { response: Response; detections: number | null } {
  const value = response.headers.get(PII_DETECTIONS_HEADER);
  const headers = new Headers(response.headers);
  headers.delete(PII_DETECTIONS_HEADER);
  const detections = value !== null && /^[0-9]{1,9}$/.test(value) ? Number(value) : null;
  const stripped = new Response(response.body, { status: response.status, statusText: response.statusText, headers });
  return { response: stripped, detections };
}
