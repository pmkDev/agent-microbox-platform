import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { forwardToModel } from "../src/model.ts";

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
