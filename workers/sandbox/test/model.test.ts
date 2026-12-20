import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { forwardToModel, forwardToPiiService, takePiiDetections } from "../src/model.ts";

const credential = "dummy-planted-credential-0000";

function sandboxRequest(url: string, init: RequestInit = {}): Request {
  return new Request(url, {
    method: "POST",
    headers: {
      "x-api-key": "dummy-secret-0000",
      authorization: "Bearer dummy-secret-0000",
      "anthropic-version": "2023-06-01",
      "content-type": "application/json",
    },
    body: '{"model":"m","max_tokens":1,"messages":[]}',
    ...init,
  });
}

describe("the model handler", () => {
  it("drops the sandbox's credentials and injects the Worker's", async () => {
    const forward = await forwardToModel(sandboxRequest("https://api.anthropic.com/v1/messages?beta=true"), "http://127.0.0.1:9/base/", credential);
    assert.ok("request" in forward);
    const upstream = forward.request;
    assert.equal(upstream.url, "http://127.0.0.1:9/base/v1/messages?beta=true");
    assert.equal(upstream.headers.get("x-api-key"), credential);
    assert.equal(upstream.headers.get("authorization"), null);
    assert.equal(upstream.headers.get("anthropic-version"), "2023-06-01");
    assert.equal(await upstream.text(), '{"model":"m","max_tokens":1,"messages":[]}');
  });

  it("forwards count_tokens too", async () => {
    const forward = await forwardToModel(sandboxRequest("https://api.anthropic.com/v1/messages/count_tokens"), "https://api.anthropic.com", credential);
    assert.ok("request" in forward);
  });

  it("refuses plain HTTP, so the credential never crosses a network unencrypted", async () => {
    const forward = await forwardToModel(sandboxRequest("http://api.anthropic.com/v1/messages"), "https://api.anthropic.com", credential);
    assert.ok("refusal" in forward);
    assert.equal(forward.refusal.status, 403);
  });

  it("refuses every path but the Messages API, and every method but POST", async () => {
    for (const request of [
      sandboxRequest("https://api.anthropic.com/v1/models"),
      sandboxRequest("https://api.anthropic.com/v1/messages/batches"),
      new Request("https://api.anthropic.com/v1/messages", { method: "GET" }),
    ]) {
      const forward = await forwardToModel(request, "https://api.anthropic.com", credential);
      assert.ok("refusal" in forward, request.url);
      assert.equal(forward.refusal.status, 404);
    }
  });

  it("refuses when the Worker holds no credential", async () => {
    const forward = await forwardToModel(sandboxRequest("https://api.anthropic.com/v1/messages"), "https://api.anthropic.com", "");
    assert.ok("refusal" in forward);
    assert.equal(forward.refusal.status, 500);
  });
});

describe("the model handler in local lite mode: the forwarder's role", () => {
  const token = "dummy-planted-credential-0000";
  const piiService = "http://10.43.0.20:8080";

  it("drops the sandbox's credentials and sends the Worker's token and the run id to the PII service", async () => {
    const forward = await forwardToPiiService(sandboxRequest("https://api.anthropic.com/v1/messages?beta=true", {
      headers: {
        "x-api-key": "dummy-secret-0000",
        authorization: "Bearer dummy-secret-0000",
        cookie: "a=b",
        "x-run-id": "chosen-by-the-agent",
        "x-amp-session": "chosen-by-the-agent",
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
      },
    }), piiService, token, "run-0001");
    assert.ok("request" in forward);
    const upstream = forward.request;
    assert.equal(upstream.url, "http://10.43.0.20:8080/v1/messages?beta=true");
    assert.equal(upstream.headers.get("authorization"), `Bearer ${token}`);
    assert.equal(upstream.headers.get("x-run-id"), "run-0001");
    assert.equal(upstream.headers.get("x-api-key"), null);
    assert.equal(upstream.headers.get("cookie"), null);
    assert.equal(upstream.headers.get("x-amp-session"), null);
    assert.equal(upstream.headers.get("anthropic-version"), "2023-06-01");
    assert.equal(await upstream.text(), '{"model":"m","max_tokens":1,"messages":[]}');
  });

  it("refuses plain HTTP, other paths and other methods, as the key proxy's role does", async () => {
    const plain = await forwardToPiiService(sandboxRequest("http://api.anthropic.com/v1/messages"), piiService, token, "run-0001");
    assert.ok("refusal" in plain);
    assert.equal(plain.refusal.status, 403);
    for (const request of [
      sandboxRequest("https://api.anthropic.com/v1/models"),
      sandboxRequest("https://api.anthropic.com/amp/v1/pseudonymize"),
      new Request("https://api.anthropic.com/v1/messages", { method: "GET" }),
    ]) {
      const forward = await forwardToPiiService(request, piiService, token, "run-0001");
      assert.ok("refusal" in forward, request.url);
      assert.equal(forward.refusal.status, 404);
    }
  });

  it("refuses when the Worker has no PII service or no token, never falling back to another upstream", async () => {
    for (const [upstream, held] of [
      ["", token],
      [piiService, ""],
    ] as const) {
      const forward = await forwardToPiiService(sandboxRequest("https://api.anthropic.com/v1/messages"), upstream, held, "run-0001");
      assert.ok("refusal" in forward);
      assert.equal(forward.refusal.status, 500);
    }
  });

  it("refuses a call for a run that is over", async () => {
    const forward = await forwardToPiiService(sandboxRequest("https://api.anthropic.com/v1/messages"), piiService, token, null);
    assert.ok("refusal" in forward);
    assert.equal(forward.refusal.status, 403);
  });
});

describe("the PII service's detection count on the way back", () => {
  function answer(headers: Record<string, string>): Response {
    return new Response('{"type":"message"}', { status: 200, headers: { "content-type": "application/json", ...headers } });
  }

  it("is taken off the answer, so the sandbox never sees it, and counted", async () => {
    const { response, detections } = takePiiDetections(answer({ "x-amp-pii-detections": "3", "request-id": "r" }));
    assert.equal(detections, 3);
    assert.equal(response.headers.get("x-amp-pii-detections"), null);
    assert.equal(response.headers.get("request-id"), "r");
    assert.equal(response.status, 200);
    assert.equal(await response.text(), '{"type":"message"}');
  });

  it("counts nothing for an answer without a valid count, and still takes the header off", () => {
    for (const value of [undefined, "", "-1", "1.5", "2x", "99999999999999999999"]) {
      const { response, detections } = takePiiDetections(answer(value === undefined ? {} : { "x-amp-pii-detections": value }));
      assert.equal(detections, null, String(value));
      assert.equal(response.headers.get("x-amp-pii-detections"), null);
    }
    assert.equal(takePiiDetections(answer({ "x-amp-pii-detections": "0" })).detections, 0);
  });
});
