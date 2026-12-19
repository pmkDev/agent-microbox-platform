// The model host's outbound handler plays the key proxy's role (spec, Components;
// ADR-0003): it drops every credential the sandbox sends, injects the Worker's own, and
// forwards only the Messages API paths to the configured upstream. Pure: the node tests
// check it directly.

export const MODEL_PATHS: ReadonlySet<string> = new Set(["/v1/messages", "/v1/messages/count_tokens"]);

// Whatever the sandbox sends that could carry or choose a credential.
const DROPPED_HEADERS = [
  "authorization",
  "proxy-authorization",
  "x-api-key",
  "cookie",
  "anthropic-dangerous-direct-browser-access",
];

export type Forward = { request: Request } | { refusal: Response };

/**
 * The request to send upstream for a request the sandbox made to the model host, or the
 * refusal to answer it with.
 */
export async function forwardToModel(request: Request, upstream: string, credential: string): Promise<Forward> {
  const url = new URL(request.url);
  if (url.protocol !== "https:") {
    return refuse(403, "the model host is reachable only over HTTPS");
  }
  if (request.method !== "POST" || !MODEL_PATHS.has(url.pathname)) {
    return refuse(404, `${request.method} ${url.pathname} is not a Messages API path`);
  }
  if (credential.length === 0) return refuse(500, "the Worker holds no model credential");
  const target = new URL(upstream);
  target.pathname = `${target.pathname.replace(/\/$/, "")}${url.pathname}`;
  target.search = url.search;
  const headers = new Headers(request.headers);
  for (const name of DROPPED_HEADERS) headers.delete(name);
  headers.delete("host");
  headers.set("x-api-key", credential);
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
