// The container SandboxBackend (spec, Components; ADR-0003, ADR-0009): one container per
// run, started by a RunSandbox Durable Object with Cloudflare Sandbox SDK 1.0's Container
// API and `enableInternet: false`. Only HTTP on port 80 and HTTPS on port 443 leave a
// container, and only through the outbound handlers installed here:
//
//   - one handler per allowed host; the only allowed host is the model host, whose
//     handler passes the call to the PII service with the run id and the Worker's token,
//     as a run's forwarder does in full mode (ModelOutbound; ADR-0014). The live demo
//     replaces it with its own (src/demo/index.ts);
//   - every other host, HTTP and HTTPS, reaches DeniedOutbound, which records a denial
//     event and fails the request.
//
// The Python ContainerBackend (packages/amp-sandbox, amp_sandbox.container) drives it
// through the HTTP API below; docs/container-backend.md describes both.

import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";

import {
  type EventRecord,
  type ExecOutcome,
  type RunSummary,
  denial,
  egressAllowed,
  event,
  limitReached,
  runFinished,
  summarize,
  toJsonl,
} from "./events.ts";
import { forwardToPiiService, takePiiDetections } from "./model.ts";
import { MAX_PATCH_BYTES, type Violation, patchRejected, rejection, violations } from "./patch.ts";
import {
  type BoxConfig,
  DUMMY_MODEL_KEY,
  MAX_BODY_BYTES,
  ProtocolError,
  SANDBOX_ID,
  type StartRequest,
  authorized,
  newSandboxId,
  parseAgentImages,
  parseExecRequest,
  parseStartRequest,
  toBase64,
} from "./protocol.ts";

export interface Env {
  SANDBOX: DurableObjectNamespace<RunSandbox>;
  REGISTRY: DurableObjectNamespace<Registry>;
  /** Bearer token the sandbox service sends. A secret; a dummy locally. */
  API_TOKEN: string;
  /** The live demo's model credential (src/demo/index.ts). A secret; unset locally. */
  MODEL_CREDENTIAL?: string;
  /** Locally: the Worker's token for the PII service (a secret ./setup makes). */
  PII_SERVICE_TOKEN?: string;
  /** The host the agent calls for the model (its ANTHROPIC_BASE_URL). */
  MODEL_HOST: string;
  /** Where the model handler forwards to: the PII service locally, Anthropic in the demo. */
  MODEL_UPSTREAM: string;
  /** JSON: agent definition image name -> container image (a key of `containers.images`). */
  AGENT_IMAGES: string;
  /** The sandboxes' instance type (the live demo sets it); the runtime's default otherwise. */
  SANDBOX_INSTANCE?: "lite" | "basic" | "standard-1";
}

interface SandboxProps {
  sandbox: string;
}

const CA_PATH = "/etc/cloudflare/certs/cloudflare-containers-ca.crt";
const AGENT_USER = "agent";
const WORKSPACE = "/workspace";
/** What amp-sandbox-prepare refuses the repository for, by its exit code. */
const REFUSALS: Partial<Record<number, "repository_config" | "toolchain">> = { 6: "repository_config", 7: "toolchain" };
/** Where the image has each toolchain, as agent-microbox puts it into a box. */
const TOOLCHAINS = "/opt/microbox/toolchains";
/** Where the scripts that install a repository's packages look for them (amp_sandbox.package_folder). */
const PACKAGES_DIR = "/opt/microbox/packages";
/** What a check box may put into its report (amp_sandbox.checks, MAX_REPORT_BYTES). */
const MAX_REPORT_BYTES = 1024 * 1024;
// A container without a request for this long is stopped, or for longer than its run's limit
// plus the margin when that is more.
const INACTIVITY_MS = 40 * 60 * 1000;
const INACTIVITY_MARGIN_MS = 10 * 60 * 1000;

const MODEL_VARIABLES = [
  "ANTHROPIC_MODEL",
  "ANTHROPIC_DEFAULT_FABLE_MODEL",
  "ANTHROPIC_DEFAULT_OPUS_MODEL",
  "ANTHROPIC_DEFAULT_SONNET_MODEL",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL",
  "ANTHROPIC_SMALL_FAST_MODEL",
];

// The environment of every command in the sandbox. exec() inherits nothing from start(). The
// image trusts the Cloudflare CA system-wide once amp-sandbox-prepare ran; Node and Claude
// Code read only this. The repository's toolchains come first on PATH.
function boxEnvironment(config: BoxConfig | null): Record<string, string> {
  const toolchains = (config?.toolchains ?? []).map(({ name, version }) => `${TOOLCHAINS}/${name}/${version}/bin`);
  return {
    HOME: "/home/agent",
    PATH: [...toolchains, "/usr/local/bin", "/usr/bin", "/bin"].join(":"),
    LANG: "C.UTF-8",
    NODE_EXTRA_CA_CERTS: CA_PATH,
  };
}

// What the agent has besides, and a check has not. `model` stands under every name Claude
// Code asks for a model by, so that its helpers and subagents use it too, as in full mode
// (amp_sandbox.microvm_runner).
function modelEnvironment(env: Env, model: string | null): Record<string, string> {
  return {
    ANTHROPIC_API_KEY: DUMMY_MODEL_KEY,
    ANTHROPIC_BASE_URL: `https://${env.MODEL_HOST}`,
    ...(model === null ? {} : Object.fromEntries(MODEL_VARIABLES.map((name) => [name, model]))),
  };
}

// --- Outbound handlers --------------------------------------------------------------------

/** The model host's handler: the forwarder's role, towards the PII service. */
export class ModelOutbound extends WorkerEntrypoint<Env, SandboxProps> {
  override async fetch(request: Request): Promise<Response> {
    const sandbox = this.env.SANDBOX.getByName(this.ctx.props.sandbox);
    const forward = await forwardToPiiService(request, this.env.MODEL_UPSTREAM, this.env.PII_SERVICE_TOKEN ?? "", await sandbox.runId());
    if ("refusal" in forward) return forward.refusal;
    await sandbox.allow(request.url);
    // The PII service's detection count is run metadata (the PII detection rate), never
    // the sandbox's: taken off here, as the forwarder does in full mode.
    const { response, detections } = takePiiDetections(await fetch(forward.request));
    if (detections !== null) await sandbox.countPii(detections);
    return response;
  }
}

/** Every host without a handler: record a denial and fail the request. */
export class DeniedOutbound extends WorkerEntrypoint<Env, SandboxProps> {
  override async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    await this.env.SANDBOX.getByName(this.ctx.props.sandbox).deny(url.href);
    return blocked(url.hostname);
  }
}

// A handler can only answer with an HTTP response, and a client treats a 403 as a
// completed request. The answer is cut short instead: the client reads the reason, then
// the transfer fails (curl exits 18), so no tool mistakes it for the host's answer.
export function blocked(host: string): Response {
  const reason = new TextEncoder().encode(`amp: ${host} is blocked: it has no outbound handler\n`);
  const { readable, writable } = new FixedLengthStream(reason.length + 1);
  const writer = writable.getWriter();
  void writer
    .write(reason)
    .then(() => writer.abort(new Error("blocked")))
    .catch(() => undefined);
  return new Response(readable, { status: 403, headers: { "content-type": "text/plain" } });
}

// --- One sandbox ----------------------------------------------------------------------------

interface Meta {
  sandbox: string;
  runId: string;
  baseCommit: string;
  task: string;
  model: string | null;
  config: BoxConfig | null;
  /** AMP's directory in the workspace of a check box; null in the agent's sandbox. */
  checks: string | null;
  /** Where a package that ended the agent's sandbox is named; null without packages. */
  problem: string | null;
  containerImage: string;
  startedAt: number;
}

interface ExecRecord extends ExecOutcome {
  wallClockLimitMs: number;
}

export type Result<T> = { ok: true; value: T } | { ok: false; error: "gone" | "conflict" | "start_failed" | "repository_config" | "toolchain"; message: string };

/** The model requests the PII service scanned for a run, and the PII values it detected. */
export interface PiiCounts {
  model_requests: number;
  detections: number;
}

interface Ran {
  exitCode: number;
  stdout: Uint8Array;
  stderr: string;
}

export interface Outputs {
  patch: string;
  /** What a check box says of its checks, base64; only there, and after an exit 0. */
  report?: string;
  /** Which package ended the agent's sandbox, base64, if one did (amp_sandbox.package_folder). */
  problem?: string;
  events: string;
  summary: RunSummary;
  /** Locally, where the model path goes through the PII service; absent without a request. */
  pii?: PiiCounts;
}

interface SandboxState extends DurableObjectState {
  readonly exports: Cloudflare.Exports & {
    readonly ModelOutbound: LoopbackForExport<typeof ModelOutbound>;
    readonly DeniedOutbound: LoopbackForExport<typeof DeniedOutbound>;
  };
}

/** One run's container, its events and outcome. Named by the sandbox id. */
export class RunSandbox extends DurableObject<Env> {
  readonly #container: Container;
  readonly #exports: SandboxState["exports"];
  /** While the task runs: ends it because the run is stopped. */
  #stopTask: (() => void) | undefined;

  constructor(ctx: SandboxState, env: Env) {
    super(ctx, env);
    if (ctx.container === undefined) throw new Error("the container binding is not configured");
    this.#container = ctx.container;
    this.#exports = ctx.exports;
  }

  async start(sandbox: string, request: StartRequest, containerImage: string): Promise<Result<null>> {
    if (this.#meta() !== undefined || this.#container.running) {
      return { ok: false, error: "conflict", message: `sandbox ${sandbox} exists` };
    }
    const image = this.#container.images[containerImage];
    if (image === undefined) {
      return { ok: false, error: "start_failed", message: `no container image ${containerImage}` };
    }
    const meta: Meta = {
      sandbox,
      runId: request.runId,
      baseCommit: request.baseCommit,
      task: request.task,
      model: request.agent.model,
      config: request.config,
      checks: request.check?.directory ?? null,
      problem: request.problem,
      containerImage,
      startedAt: Date.now(),
    };
    this.ctx.storage.kv.put("meta", meta);
    let cpus: number;
    try {
      this.#container.start({
        image,
        enableInternet: false,
        labels: { "amp-sandbox": sandbox },
        env: size(request.config),
        ...(this.env.SANDBOX_INSTANCE === undefined ? {} : { instance: this.env.SANDBOX_INSTANCE }),
      });
      // Before any command runs: one handler per allowed host, then everything else. A check
      // box has no allowed host.
      const props = { props: { sandbox } };
      if (request.check === null) {
        await this.#container.interceptOutboundHttps(this.env.MODEL_HOST, this.#exports.ModelOutbound(props));
      }
      await this.#container.interceptOutboundHttps("*", this.#exports.DeniedOutbound(props));
      await this.#container.interceptAllOutboundHttp(this.#exports.DeniedOutbound(props));
      await this.#container.setInactivityTimeout(INACTIVITY_MS);
      const { check, config } = request;
      const prepared = await this.#run(
        ["/usr/local/bin/amp-sandbox-prepare", request.baseCommit, ...(check === null ? [] : [check.directory, ...check.commands])],
        "root",
        "/",
        {
          AMP_CONFIG: config === null ? "unread" : "read",
          AMP_TOOLCHAINS: (config?.toolchains ?? []).map(({ name, version }) => `${name}@${version}`).join(" "),
          ...size(config),
          AMP_PATCH_BYTES: String(check?.patch.length ?? 0),
        },
        ...(check === null ? [] : [check.patch]),
        request.bundle,
      );
      const refusal = REFUSALS[prepared.exitCode];
      if (refusal !== undefined) {
        await this.destroy();
        return { ok: false, error: refusal, message: prepared.stderr.trim().slice(-2000) };
      }
      if (prepared.exitCode !== 0) {
        throw new Error(`the workspace could not be prepared: ${prepared.stderr.slice(-2000)}`);
      }
      cpus = Number(new TextDecoder().decode(prepared.stdout).trim());
    } catch (cause) {
      await this.destroy();
      return { ok: false, error: "start_failed", message: describe(cause) };
    }
    this.record(
      event(request.runId, "run_started", new Date(), {
        policy: {
          profiles: request.check === null ? request.agent.profiles : ["offline"],
          project_policy: { commit: request.baseCommit },
          egress_allow: request.check === null ? [this.env.MODEL_HOST] : [],
          tls_interception: true,
          secrets: [],
          ...configured(request.config, cpus),
        },
        image: request.agent.image,
        backend: "container",
        container_image: containerImage,
      }),
    );
    return { ok: true, value: null };
  }

  /**
   * Unpack the packages of the repository's lockfiles, which AMP has fetched and checked, before
   * the task runs. They are the agent's, as in a box of microbox: npm writes next to its cache.
   * They are not read into memory here: there can be 1000 MiB.
   */
  async packages(archive: ReadableStream<Uint8Array>): Promise<Result<null>> {
    if (this.#meta() === undefined || !this.#container.running) return gone(this.ctx.id.name);
    if (this.ctx.storage.kv.get("exec") !== undefined) {
      return { ok: false, error: "conflict", message: "the task already ran" };
    }
    const unpack = `tar --extract --no-same-owner --directory ${PACKAGES_DIR} && chown -R -h ${AGENT_USER}: ${PACKAGES_DIR}`;
    const unpacked = await this.#exec(["/bin/sh", "-c", `umask 022; mkdir -p ${PACKAGES_DIR} && ${unpack}`], "root", "/", {}, archive);
    if (unpacked.exitCode !== 0) {
      return { ok: false, error: "start_failed", message: `the packages could not be unpacked: ${unpacked.stderr.slice(-2000)}` };
    }
    return { ok: true, value: null };
  }

  async exec(wallClockLimitMs: number): Promise<Result<ExecOutcome>> {
    const meta = this.#meta();
    if (meta === undefined || !this.#container.running) return gone(this.ctx.id.name);
    if (this.ctx.storage.kv.get("exec") !== undefined) {
      return { ok: false, error: "conflict", message: "the task already ran" };
    }
    this.ctx.storage.kv.put("exec", "running");
    const abort = new AbortController();
    let limitHit = false;
    let stopped = false;
    this.#stopTask = () => {
      stopped = !limitHit;
      abort.abort();
    };
    const timer = setTimeout(() => {
      limitHit = !stopped;
      abort.abort();
    }, wallClockLimitMs);
    let exitCode: number | null = null;
    try {
      if (wallClockLimitMs + INACTIVITY_MARGIN_MS > INACTIVITY_MS) {
        await this.#container.setInactivityTimeout(wallClockLimitMs + INACTIVITY_MARGIN_MS);
      }
      const process = await this.#container.exec(["/bin/sh", "-c", meta.task], {
        cwd: WORKSPACE,
        user: AGENT_USER,
        env: { ...boxEnvironment(meta.config), ...(meta.checks === null ? modelEnvironment(this.env, meta.model) : {}) },
        stdout: "ignore",
        stderr: "ignore",
        signal: abort.signal,
      });
      const code = await process.exitCode.catch(() => null);
      exitCode = limitHit || stopped ? null : code;
    } catch (cause) {
      if (!limitHit && this.#meta() === undefined) return gone(meta.sandbox);
      if (!limitHit && !stopped) throw cause;
    } finally {
      this.#stopTask = undefined;
      clearTimeout(timer);
    }
    if (this.#meta() === undefined || !this.#container.running) return gone(meta.sandbox);
    // Whatever the agent left running stops now, so nothing changes the workspace or
    // reaches a handler after the run.
    await this.#run(["/bin/sh", "-c", "kill -KILL -1 2>/dev/null; exit 0"], AGENT_USER, "/", {}).catch(() => undefined);
    const outcome: ExecRecord = { exitCode, limitReached: limitHit, stopped, wallClockLimitMs };
    if (limitHit) this.record(limitReached(meta.runId, wallClockLimitMs, new Date()));
    this.ctx.storage.kv.put("exec", outcome);
    return { ok: true, value: { exitCode, limitReached: limitHit } };
  }

  /** End the task, whose exec then returns, and leave the sandbox with its events. */
  stop(): Result<null> {
    if (this.#meta() === undefined || !this.#container.running) return gone(this.ctx.id.name);
    const exec = this.ctx.storage.kv.get<ExecRecord | "running">("exec");
    if (exec === undefined || (exec === "running" && this.#stopTask === undefined)) {
      return { ok: false, error: "conflict", message: "the task is not running" };
    }
    this.#stopTask?.();
    return { ok: true, value: null };
  }

  async collect(): Promise<Result<Outputs>> {
    const meta = this.#meta();
    if (meta === undefined || !this.#container.running) return gone(this.ctx.id.name);
    const outcome = this.ctx.storage.kv.get<ExecRecord | "running">("exec");
    if (outcome === undefined || outcome === "running") {
      return { ok: false, error: "conflict", message: "the task has not run" };
    }
    let patch: Uint8Array = new Uint8Array();
    let refused: Violation[] = [];
    let report: Uint8Array | undefined;
    let problem: Uint8Array | undefined;
    if (meta.checks !== null) {
      // All that leaves a check box: its report, whatever the checks made of the workspace.
      if (!outcome.limitReached && outcome.exitCode === 0) report = await this.#read(`${meta.checks}/report`);
    } else if (!outcome.limitReached && outcome.exitCode === 0) {
      // Like microbox: a patch is collected only after the agent exited 0, and none of it is
      // kept when it changes what no run may change.
      patch = await this.#diff(meta.baseCommit);
      refused = violations(patch);
      if (refused.length > 0) patch = new Uint8Array();
      // Such a sandbox has nothing but this file in its workspace that is new, and its patch is
      // dropped by the caller.
      if (meta.problem !== null && (await this.#exists(meta.problem))) problem = await this.#read(meta.problem);
    }
    let summary = this.ctx.storage.kv.get<RunSummary>("summary");
    if (summary === undefined) {
      if (refused.length > 0) {
        outcome.patchRejected = rejection(refused);
        this.record(patchRejected(meta.runId, refused, new Date()));
      }
      summary = summarize(meta.runId, this.#events(), outcome, Date.now() - meta.startedAt, outcome.wallClockLimitMs);
      this.record(runFinished(summary, new Date()));
      this.ctx.storage.kv.put("summary", summary);
    }
    const pii = this.ctx.storage.kv.get<PiiCounts>("pii");
    return {
      ok: true,
      value: {
        patch: toBase64(patch),
        events: toJsonl(this.#events()),
        summary,
        ...(report === undefined ? {} : { report: toBase64(report) }),
        ...(problem === undefined ? {} : { problem: toBase64(problem) }),
        ...(pii === undefined ? {} : { pii }),
      },
    };
  }

  async #exists(file: string): Promise<boolean> {
    const look = await this.#run(["/bin/sh", "-c", '[ -e "$1" ] || [ -L "$1" ] || echo no', "sh", file], AGENT_USER, WORKSPACE, {});
    if (look.exitCode !== 0) throw new Error(`${file} could not be looked for: ${look.stderr.slice(-2000)}`);
    return look.stdout.length === 0;
  }

  /** Read as the agent's user, because a check may have put a link in the report's place. */
  async #read(file: string): Promise<Uint8Array> {
    const read = ["/usr/bin/timeout", "30", "/usr/bin/head", "-c", String(MAX_REPORT_BYTES), file];
    const report = await this.#run(read, AGENT_USER, WORKSPACE, {});
    if (report.exitCode !== 0) throw new Error(`${file} could not be read: ${report.stderr.slice(-2000)}`);
    return report.stdout;
  }

  /** The patch, or so much of it that it is too large. */
  async #diff(baseCommit: string): Promise<Uint8Array> {
    const collect = ["/usr/bin/timeout", "--kill-after=5", "240", "/usr/local/bin/amp-sandbox-diff"];
    const diff = await this.#run([...collect, baseCommit, String(MAX_PATCH_BYTES + 1)], "root", "/", {});
    if (diff.exitCode !== 0) throw new Error(`the patch could not be collected: ${diff.stderr.slice(-2000)}`);
    return diff.stdout;
  }

  /** Stop the container and forget the run. Idempotent; safe while exec runs. */
  async destroy(): Promise<void> {
    this.ctx.storage.kv.delete("meta");
    try {
      if (this.#container.running) await this.#container.destroy();
    } finally {
      await this.ctx.storage.deleteAll();
    }
  }

  alive(): boolean {
    return this.#meta() !== undefined && this.#container.running;
  }

  /** One model request the PII service scanned for this run, with its detections. */
  countPii(detections: number): void {
    if (this.#meta() === undefined) return;
    const pii = this.ctx.storage.kv.get<PiiCounts>("pii") ?? { model_requests: 0, detections: 0 };
    this.ctx.storage.kv.put("pii", { model_requests: pii.model_requests + 1, detections: pii.detections + detections });
  }

  /** The run's id while it lasts, for the model handler's X-Run-Id; null after. */
  runId(): string | null {
    return this.#meta()?.runId ?? null;
  }

  /** An event from an outbound handler or this object; dropped once the run is gone. */
  record(record: EventRecord): void {
    const meta = this.#meta();
    if (meta === undefined) return;
    const sequence = (this.ctx.storage.kv.get<number>("sequence") ?? 0) + 1;
    this.ctx.storage.kv.put("sequence", sequence);
    this.ctx.storage.kv.put(`event:${String(sequence).padStart(8, "0")}`, { ...record, run_id: meta.runId });
  }

  allow(href: string): void {
    const meta = this.#meta();
    if (meta !== undefined) this.record(egressAllowed(meta.runId, new URL(href), new Date()));
  }

  deny(href: string): void {
    const meta = this.#meta();
    if (meta !== undefined) this.record(denial(meta.runId, new URL(href), new Date()));
  }

  #meta(): Meta | undefined {
    return this.ctx.storage.kv.get<Meta>("meta");
  }

  #events(): EventRecord[] {
    return Array.from(this.ctx.storage.kv.list<EventRecord>({ prefix: "event:" }), ([, record]) => record);
  }

  #run(argv: string[], user: string, cwd: string, env: Record<string, string>, ...stdin: Uint8Array[]): Promise<Ran> {
    return this.#exec(argv, user, cwd, env, stdin.length === 0 ? null : new Blob(stdin).stream());
  }

  async #exec(
    argv: string[],
    user: string,
    cwd: string,
    env: Record<string, string>,
    stdin: ReadableStream | null,
  ): Promise<Ran> {
    const process = await this.#container.exec(argv, {
      cwd,
      user,
      env: { PATH: "/usr/local/bin:/usr/bin:/bin", ...env },
      ...(stdin === null ? {} : { stdin }),
    });
    const output = await process.output();
    return { exitCode: output.exitCode, stdout: new Uint8Array(output.stdout), stderr: new TextDecoder().decode(output.stderr) };
  }
}

// --- The repository config --------------------------------------------------------------------

/** A box's size in full mode (amp_sandbox.repository_config, DEFAULT_LIMITS). */
const DEFAULT_MEMORY_MIB = 4096;
const DEFAULT_VCPUS = 2;

/**
 * The size of the container in its environment, both values when the repository names one of
 * them. workerd's own way to a size (`instance`) does nothing under wrangler dev, and it does
 * not pass labels on to Docker, so deploy/lite-sidecar-guard.sh reads these and sets them with
 * Docker; amp-sandbox-prepare waits for that.
 */
function size(config: BoxConfig | null): Record<string, string> {
  const value = (name: string): number | undefined => config?.limits.find((limit) => limit.name === name)?.value;
  const [memory, vcpus] = [value("memory_mib"), value("vcpus")];
  if (memory === undefined && vcpus === undefined) return {};
  return { AMP_MEMORY_MIB: String(memory ?? DEFAULT_MEMORY_MIB), AMP_VCPUS: String(vcpus ?? DEFAULT_VCPUS) };
}

/**
 * What the repository config did, for the run's events, as microbox records it. The container
 * has `cpus` CPUs, which are fewer than it asks for on a machine that has not as many.
 */
function configured(config: BoxConfig | null, cpus: number): Record<string, unknown> {
  const toolchains = config?.toolchains ?? [];
  const limits = config?.limits ?? [];
  return {
    ...(toolchains.length === 0 ? {} : { toolchains: toolchains.map((toolchain) => ({ ...toolchain, origin: "caller" })) }),
    ...(limits.length === 0
      ? {}
      : {
          limits: limits.map(({ name, value, reason }) => ({
            limit: name,
            value,
            reason,
            origin: "project",
            // Docker cannot bound a container's disk on every machine (docs/limits.md).
            ...(name === "disk_mib" || (name === "vcpus" && cpus !== value) ? { enforced: false } : {}),
          })),
        }),
  };
}

function gone(sandbox: string | undefined): { ok: false; error: "gone"; message: string } {
  return { ok: false, error: "gone", message: `sandbox ${sandbox ?? "(unknown)"} does not exist` };
}

// --- The list of sandboxes ------------------------------------------------------------------

/** Which sandboxes exist, so `live()` and `amp kill` reach every one. A single instance. */
export class Registry extends DurableObject<Env> {
  add(sandbox: string): void {
    this.ctx.storage.kv.put(sandbox, true);
  }

  remove(sandbox: string): void {
    this.ctx.storage.kv.delete(sandbox);
  }

  list(): string[] {
    return Array.from(this.ctx.storage.kv.list(), ([sandbox]) => sandbox);
  }
}

// --- HTTP API -------------------------------------------------------------------------------

const ROUTE = /^\/v1\/sandboxes(?:\/([^/]+)(?:\/(exec|stop|outputs|packages))?)?$/;

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/healthz" && request.method === "GET") return Response.json({ ok: true });
    if (!authorized(request.headers.get("authorization"), env.API_TOKEN)) {
      return Response.json({ error: "unauthorized" }, { status: 401 });
    }
    const match = ROUTE.exec(url.pathname);
    if (match === null) return Response.json({ error: "not found" }, { status: 404 });
    const [, sandbox, resource] = match;
    if (sandbox !== undefined && !SANDBOX_ID.test(sandbox)) {
      return Response.json({ error: "not a sandbox id" }, { status: 404 });
    }
    const registry = env.REGISTRY.getByName("registry");
    try {
      if (sandbox === undefined && request.method === "POST") return await start(request, env, registry);
      if (sandbox === undefined && request.method === "GET") return Response.json({ sandboxes: await live(env, registry) });
      if (sandbox === undefined) return methodNotAllowed();
      const stub = env.SANDBOX.getByName(sandbox);
      if (resource === "exec" && request.method === "POST") {
        const { wallClockLimitMs } = parseExecRequest(await body(request));
        return answer(await stub.exec(wallClockLimitMs), (outcome) => ({
          exit_code: outcome.exitCode,
          limit_reached: outcome.limitReached,
        }));
      }
      if (resource === "packages" && request.method === "PUT") {
        if (request.body === null) throw new ProtocolError(400, "the packages are a tar archive");
        const taken = await stub.packages(request.body);
        return taken.ok ? new Response(null, { status: 204 }) : answer(taken, (value) => value);
      }
      if (resource === "stop" && request.method === "POST") {
        const stopped = await stub.stop();
        return stopped.ok ? new Response(null, { status: 204 }) : answer(stopped, (value) => value);
      }
      if (resource === "outputs" && request.method === "GET") return answer(await stub.collect(), (outputs) => outputs);
      if (resource === undefined && request.method === "DELETE") {
        await stub.destroy();
        await registry.remove(sandbox);
        return new Response(null, { status: 204 });
      }
      return methodNotAllowed();
    } catch (cause) {
      if (cause instanceof ProtocolError) return Response.json({ error: cause.message }, { status: cause.status });
      console.error({ event: "amp-sandbox.request.failed", path: url.pathname, error: describe(cause) });
      return Response.json({ error: "the sandbox request failed" }, { status: 500 });
    }
  },
} satisfies ExportedHandler<Env>;

async function start(request: Request, env: Env, registry: DurableObjectStub<Registry>): Promise<Response> {
  const parsed = parseStartRequest(await body(request));
  const containerImage = parseAgentImages(env.AGENT_IMAGES).get(parsed.agent.image);
  if (containerImage === undefined) {
    throw new ProtocolError(422, `no container image for agent image ${parsed.agent.image}`);
  }
  const sandbox = newSandboxId();
  // Registered first, so a sandbox is never alive without being listed.
  await registry.add(sandbox);
  const started = await env.SANDBOX.getByName(sandbox).start(sandbox, parsed, containerImage);
  if (!started.ok) {
    await registry.remove(sandbox);
    return Response.json({ error: started.error, message: started.message }, { status: started.error === "conflict" ? 409 : 422 });
  }
  return Response.json({ sandbox }, { status: 201 });
}

async function live(env: Env, registry: DurableObjectStub<Registry>): Promise<string[]> {
  const sandboxes: string[] = [];
  for (const sandbox of await registry.list()) {
    if (await env.SANDBOX.getByName(sandbox).alive()) sandboxes.push(sandbox);
    else await registry.remove(sandbox);
  }
  return sandboxes;
}

function answer<T>(result: Result<T>, render: (value: T) => unknown): Response {
  if (result.ok) return Response.json(render(result.value));
  const status = result.error === "gone" ? 410 : result.error === "conflict" ? 409 : 422;
  return Response.json({ error: result.error, message: result.message }, { status });
}

async function body(request: Request): Promise<unknown> {
  const length = Number(request.headers.get("content-length") ?? "0");
  if (length > MAX_BODY_BYTES) throw new ProtocolError(413, "the body is too large");
  try {
    return JSON.parse(await request.text()) as unknown;
  } catch {
    throw new ProtocolError(400, "the body is not JSON");
  }
}

function methodNotAllowed(): Response {
  return Response.json({ error: "method not allowed" }, { status: 405 });
}

function describe(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause);
}
