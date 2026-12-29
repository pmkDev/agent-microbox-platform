import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { ProtocolError, authorized, parseAgentImages, parseExecRequest, parseStartRequest, toBase64 } from "../src/protocol.ts";

const valid = {
  run_id: "20261219T193214Z-b85fa8c258ae9afd",
  base_commit: "a".repeat(40),
  task: "true",
  agent: { name: "claude-code", image: "microbox-claude", profiles: ["offline"], model: "claude-haiku-5-5" },
  config: { toolchains: [], limits: [] },
  check: null,
  problem: null,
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

  it("says what the repository config asks for, or that nobody could read it", () => {
    const config = {
      toolchains: [{ name: "python", version: "3.13.18" }],
      limits: [{ name: "memory_mib", value: 8192, reason: "linking needs it" }],
    };
    assert.deepEqual(parseStartRequest({ ...valid, config }).config, config);
    assert.equal(parseStartRequest({ ...valid, config: null }).config, null);
  });

  it("is refused with a config that could say more than toolchains and limits", () => {
    const [toolchains, limits] = [[], []];
    refused({ ...valid, config: { toolchains, limits, egress: ["example.com"] } });
    for (const name of ["../node", "a b", "", 5]) refused({ ...valid, config: { toolchains: [{ name, version: "1.0" }], limits } });
    for (const version of ["../1", "1 2", "$(id)", ""]) {
      refused({ ...valid, config: { toolchains: [{ name: "node", version }], limits } });
    }
    for (const limit of [
      { name: "pids", value: 1, reason: null },
      { name: "vcpus", value: 0, reason: null },
      { name: "vcpus", value: "2", reason: null },
      { name: "vcpus", value: 2, reason: 5 },
    ]) {
      refused({ ...valid, config: { toolchains, limits: [limit] } });
    }
  });

  it("can be one for a check box, with the patch and the commands", () => {
    const check = { patch: toBase64(new TextEncoder().encode("diff")), directory: ".amp-checks-0123456789abcdef", commands: ["make test"] };
    const parsed = parseStartRequest({ ...valid, check }).check;
    assert.equal(new TextDecoder().decode(parsed?.patch), "diff");
    assert.deepEqual([parsed?.directory, parsed?.commands], [".amp-checks-0123456789abcdef", ["make test"]]);
    for (const directory of [".amp-checks-0", "..", "a/b", "/tmp", ""]) refused({ ...valid, check: { ...check, directory } });
    for (const problem of ["problem", ".amp-packages-0/problem", "../.amp-packages-0123456789abcdef/problem", 5]) refused({ ...valid, problem });
    for (const commands of [[5], "make test", ["x".repeat(4097)]]) refused({ ...valid, check: { ...check, commands } });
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
