import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { ProtocolError, authorized, parseAgentImages, parseExecRequest, parseStartRequest, toBase64 } from "../src/protocol.ts";

const valid = {
  run_id: "20261219T193214Z-b85fa8c258ae9afd",
  base_commit: "a".repeat(40),
  task: "true",
  agent: { name: "claude-code", image: "microbox-claude", profiles: ["offline"], model: "claude-haiku-5-5" },
  workspace_bundle: toBase64(new TextEncoder().encode("# v2 git bundle\n")),
};

function refused(body: unknown, status = 400): void {
  assert.throws(
    () => parseStartRequest(body),
    (error: unknown) => error instanceof ProtocolError && error.status === status,
  );
}

describe("a start request", () => {
  it("is parsed when it has exactly the fields", () => {
    const parsed = parseStartRequest(valid);
    assert.equal(parsed.runId, valid.run_id);
    assert.deepEqual(parsed.agent, valid.agent);
    assert.equal(new TextDecoder().decode(parsed.bundle), "# v2 git bundle\n");
  });

  it("is refused with an extra field, so a caller cannot add to the policy", () => {
    refused({ ...valid, egress_allow: ["example.com"] });
    refused({ ...valid, agent: { ...valid.agent, secret_source: "x" } });
  });

  it("is refused without a field", () => {
    const { task: _task, ...missing } = valid;
    refused(missing);
  });

  it("may name no model, and is refused with an odd one", () => {
    assert.equal(parseStartRequest({ ...valid, agent: { ...valid.agent, model: null } }).agent.model, null);
    for (const model of ["", "a b", "$(id)", 5]) refused({ ...valid, agent: { ...valid.agent, model } });
    const { model: _model, ...unnamed } = valid.agent;
    refused({ ...valid, agent: unnamed });
  });

  it("is refused with a short or upper-case commit id", () => {
    refused({ ...valid, base_commit: "abc123" });
    refused({ ...valid, base_commit: "A".repeat(40) });
  });

  it("is refused with a run id that is not a plain name", () => {
    refused({ ...valid, run_id: "../escape" });
    refused({ ...valid, run_id: "" });
  });

  it("is refused with a bundle that is not base64", () => {
    refused({ ...valid, workspace_bundle: "%%%" });
  });

  it("is refused when it is not an object", () => {
    refused([]);
    refused(null);
  });
});

describe("an exec request", () => {
  it("takes a wall-clock limit between 1 ms and 60 minutes", () => {
    for (const limit of [1, 1000, 60 * 60 * 1000]) {
      assert.deepEqual(parseExecRequest({ wall_clock_limit_ms: limit }), { wallClockLimitMs: limit });
    }
    for (const limit of [0, 1.5, 60 * 60 * 1000 + 1, "1000"]) {
      assert.throws(() => parseExecRequest({ wall_clock_limit_ms: limit }), ProtocolError);
    }
  });
});

describe("the API token", () => {
  it("matches only the exact bearer header", () => {
    assert.equal(authorized("Bearer dummy-token-0000", "dummy-token-0000"), true);
    assert.equal(authorized("Bearer dummy-token-0001", "dummy-token-0000"), false);
    assert.equal(authorized("Bearer dummy-token-0000x", "dummy-token-0000"), false);
    assert.equal(authorized("dummy-token-0000", "dummy-token-0000"), false);
    assert.equal(authorized(null, "dummy-token-0000"), false);
  });

  it("never matches when the Worker has no token", () => {
    assert.equal(authorized("Bearer ", ""), false);
  });
});

describe("the agent image map", () => {
  it("maps agent images to container images and refuses odd names", () => {
    assert.equal(parseAgentImages('{"microbox-claude": "agent"}').get("microbox-claude"), "agent");
    assert.throws(() => parseAgentImages('{"../x": "agent"}'), ProtocolError);
  });
});
