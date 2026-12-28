// The Worker's HTTP API, as the Python ContainerBackend (amp_sandbox.container) calls it.
// Pure: no Workers runtime APIs, so the node tests check it directly.

export const SANDBOX_ID = /^ctr-[0-9a-f]{32}$/;
/** The model key every agent sees (amp_common.ids.DUMMY_CREDENTIAL): never a real one. */
export const DUMMY_MODEL_KEY = "dummy-secret-0000";
// Run ids as the sandbox service makes them (agent-microbox's format), and the contract
// suite's plain names.
const RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const COMMIT = /^[0-9a-f]{40}([0-9a-f]{24})?$/;
const NAME = /^[a-z0-9][a-z0-9._-]{0,62}$/;
// A model id, or an Ollama tag (amp_sandbox_service.agents checks the same).
const MODEL = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
export const MAX_TASK_BYTES = 64 * 1024;
export const MAX_BUNDLE_BYTES = 32 * 1024 * 1024;
export const MAX_BODY_BYTES = Math.ceil((MAX_BUNDLE_BYTES * 4) / 3) + 2 * MAX_TASK_BYTES;
// The most time a caller of the run interface can give a run (docs/run-interface.md).
export const MAX_WALL_CLOCK_LIMIT_MS = 60 * 60 * 1000;

export interface AgentSpec {
  name: string;
  image: string;
  profiles: string[];
  /** The one model the agent works with; null for an agent that names its own, or none. */
  model: string | null;
}

export interface StartRequest {
  runId: string;
  baseCommit: string;
  task: string;
  agent: AgentSpec;
  /** A git bundle holding the base commit as refs/amp/base. */
  bundle: Uint8Array;
}

export interface ExecRequest {
  wallClockLimitMs: number;
}

/** A request the API refuses, with the status it answers. */
export class ProtocolError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function object(value: unknown, what: string): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new ProtocolError(400, `${what} must be a JSON object`);
  }
  return value as Record<string, unknown>;
}

function exactly(record: Record<string, unknown>, fields: readonly string[], what: string): void {
  const unknown = Object.keys(record).filter((key) => !fields.includes(key));
  const missing = fields.filter((key) => !(key in record));
  if (unknown.length > 0) throw new ProtocolError(400, `${what}: unknown fields ${unknown.join(", ")}`);
  if (missing.length > 0) throw new ProtocolError(400, `${what}: missing fields ${missing.join(", ")}`);
}

function matching(value: unknown, pattern: RegExp, field: string): string {
  if (typeof value !== "string" || !pattern.test(value)) {
    throw new ProtocolError(400, `${field} is not valid`);
  }
  return value;
}

export function parseStartRequest(body: unknown): StartRequest {
  const record = object(body, "the body");
  exactly(record, ["run_id", "base_commit", "task", "agent", "workspace_bundle"], "the body");
  const agent = object(record.agent, "agent");
  exactly(agent, ["name", "image", "profiles", "model"], "agent");
  const profiles = agent.profiles;
  if (!Array.isArray(profiles) || profiles.length > 16) {
    throw new ProtocolError(400, "agent.profiles must be a list of at most 16 names");
  }
  const task = record.task;
  if (typeof task !== "string" || task.length === 0 || utf8Length(task) > MAX_TASK_BYTES) {
    throw new ProtocolError(400, `task must be a non-empty string of at most ${MAX_TASK_BYTES} bytes`);
  }
  const bundle = record.workspace_bundle;
  if (typeof bundle !== "string" || bundle.length === 0) {
    throw new ProtocolError(400, "workspace_bundle must be a base64 git bundle");
  }
  let bytes: Uint8Array;
  try {
    bytes = fromBase64(bundle);
  } catch {
    throw new ProtocolError(400, "workspace_bundle is not base64");
  }
  if (bytes.length > MAX_BUNDLE_BYTES) {
    throw new ProtocolError(413, `workspace_bundle is larger than ${MAX_BUNDLE_BYTES} bytes`);
  }
  return {
    runId: matching(record.run_id, RUN_ID, "run_id"),
    baseCommit: matching(record.base_commit, COMMIT, "base_commit"),
    task,
    agent: {
      name: matching(agent.name, NAME, "agent.name"),
      image: matching(agent.image, NAME, "agent.image"),
      profiles: profiles.map((profile, index) => matching(profile, NAME, `agent.profiles[${index}]`)),
      model: agent.model === null ? null : matching(agent.model, MODEL, "agent.model"),
    },
    bundle: bytes,
  };
}

export function parseExecRequest(body: unknown): ExecRequest {
  const record = object(body, "the body");
  exactly(record, ["wall_clock_limit_ms"], "the body");
  const limit = record.wall_clock_limit_ms;
  if (!Number.isInteger(limit) || (limit as number) < 1 || (limit as number) > MAX_WALL_CLOCK_LIMIT_MS) {
    throw new ProtocolError(400, `wall_clock_limit_ms must be an integer from 1 to ${MAX_WALL_CLOCK_LIMIT_MS}`);
  }
  return { wallClockLimitMs: limit as number };
}

/**
 * Which container image each agent image name runs in. Configured as JSON (AGENT_IMAGES);
 * an agent whose image is not listed cannot start.
 */
export function parseAgentImages(json: string): ReadonlyMap<string, string> {
  const record = object(JSON.parse(json) as unknown, "AGENT_IMAGES");
  const images = new Map<string, string>();
  for (const [agentImage, containerImage] of Object.entries(record)) {
    images.set(matching(agentImage, NAME, "an AGENT_IMAGES key"), matching(containerImage, NAME, "an AGENT_IMAGES value"));
  }
  return images;
}

export function newSandboxId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return `ctr-${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
}

/** `Authorization: Bearer <token>`, compared in constant time. An empty token never matches. */
export function authorized(header: string | null, token: string): boolean {
  if (token.length === 0 || header === null) return false;
  const expected = new TextEncoder().encode(`Bearer ${token}`);
  const given = new TextEncoder().encode(header);
  let difference = expected.length ^ given.length;
  for (let index = 0; index < expected.length; index++) {
    difference |= (expected[index] ?? 0) ^ (given[index] ?? 0);
  }
  return difference === 0;
}

export function toBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunk));
  }
  return btoa(binary);
}

export function fromBase64(text: string): Uint8Array {
  const binary = atob(text);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

function utf8Length(text: string): number {
  return new TextEncoder().encode(text).length;
}
