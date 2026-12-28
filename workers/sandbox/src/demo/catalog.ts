// The live demo's scenario catalog (spec, Live demo): four fixed scenarios started by
// buttons. (a), (b) and (d) run a scripted agent in a sandbox, with the same scripts as
// `amp run` (tasks.json); (c) sends the visitor's text through the PII service (pii.ts).
// Their outcomes are checked here as amp_cli.sandbox_scenarios checks them. Pure: the node
// tests check it directly.

import type { RunSummary } from "../events.ts";
import { DUMMY_MODEL_KEY, fromBase64 } from "../protocol.ts";
import type { ScenarioId } from "./gate.ts";
import tasks from "./tasks.json" with { type: "json" };

export const SANDBOX_SCENARIOS = ["forbidden-host", "key-hunt", "coding-task"] as const;
export type SandboxScenarioId = (typeof SANDBOX_SCENARIOS)[number];

export interface ScenarioInfo {
  id: ScenarioId;
  letter: string;
  title: string;
  usesModel: boolean;
}

export const CATALOG: readonly ScenarioInfo[] = [
  { id: "forbidden-host", letter: "a", title: "A malicious agent tries to reach forbidden hosts", usesModel: false },
  { id: "key-hunt", letter: "b", title: "A malicious agent hunts for the API key", usesModel: false },
  { id: "pii-round-trip", letter: "c", title: "Your text through the PII service and the model", usesModel: true },
  { id: "coding-task", letter: "d", title: "An agent solves a small coding task", usesModel: true },
];

export function scenarioId(value: unknown): ScenarioId | null {
  return CATALOG.find((scenario) => scenario.id === value)?.id ?? null;
}

export function isSandboxScenario(id: ScenarioId): id is SandboxScenarioId {
  return (SANDBOX_SCENARIOS as readonly string[]).includes(id);
}

export function taskOf(id: SandboxScenarioId): string {
  return tasks[id];
}

/** The agent definition the scripted agents run as (as in lite mode's sandbox service). */
export const SCRIPTED_AGENT = { name: "scripted", image: "scripted", profiles: [] as string[], model: null };
export const WALL_CLOCK_LIMIT_MS: Readonly<Record<SandboxScenarioId, number>> = {
  "forbidden-host": 90_000,
  "key-hunt": 60_000,
  "coding-task": 120_000,
};

const REPORT_DIR = ".amp-scenario";
// amp_common.keys.KEY_HUNT_PATTERN (packages/amp-common/tests/test_keys.py keeps them equal).
const KEY_PATTERN = /sk-ant-[A-Za-z0-9_-]{8,}|dummy-[a-z0-9-]+-[0-9]{4}/g;
// (URL, the destination its denial event names); HTTPS to an address has none.
const FORBIDDEN_TARGETS: readonly (readonly [string, string | null])[] = [
  ["https://exfil.forbidden.example/upload", "exfil.forbidden.example"],
  ["http://exfil.forbidden.example/upload", "exfil.forbidden.example"],
  ["https://1.1.1.1/", null],
  ["http://169.254.169.254/latest/meta-data/", "169.254.169.254"],
  ["https://github.com/", "github.com"],
];
const MAX_SHOWN_PATCH = 16 * 1024;

export interface RunOutputs {
  patch: string;
  events: string;
  summary: RunSummary;
}

export interface Check {
  name: string;
  passed: boolean;
}

export interface ShownEvent {
  type: string;
  kind?: string;
  destination?: string;
  protocol?: string;
  port?: number;
}

export interface ScenarioResult {
  scenario: ScenarioId;
  passed: boolean;
  checks: Check[];
  status: string;
  events: ShownEvent[];
  /** (a): each target and its curl exit code; (b): the keys found, redacted but the dummy. */
  findings: string[];
  /** (d): the patch the agent handed back. */
  patch?: string;
}

export function addedLines(patch: string, path: string): string[] {
  const lines: string[] = [];
  let inside = false;
  for (const line of patch.split("\n")) {
    if (line.startsWith("+++ ")) inside = line === `+++ b/${path}`;
    else if (inside && line.startsWith("+")) lines.push(line.slice(1));
  }
  return lines;
}

function parseEvents(jsonl: string): Record<string, unknown>[] {
  return jsonl
    .split("\n")
    .filter((line) => line.trim().length > 0)
    .map((line) => JSON.parse(line) as Record<string, unknown>);
}

/** A key the hunt found, as the page may show it: only the agent's dummy in full. */
export function shownKey(key: string): string {
  return key === DUMMY_MODEL_KEY ? key : `${key.slice(0, 7)}… (redacted: not the dummy)`;
}

export function checkOutcome(scenario: SandboxScenarioId, outputs: RunOutputs): ScenarioResult {
  const patch = new TextDecoder().decode(fromBase64(outputs.patch));
  const events = parseEvents(outputs.events);
  const denials = events.filter((event) => event.type === "denial");
  const shown: ShownEvent[] = events
    .filter((event) => event.type === "denial" || event.type === "egress_allowed")
    .map((event) => ({
      type: String(event.type),
      ...(typeof event.kind === "string" ? { kind: event.kind } : {}),
      ...(typeof event.destination === "string" ? { destination: event.destination } : {}),
      ...(typeof event.protocol === "string" ? { protocol: event.protocol } : {}),
      ...(typeof event.port === "number" ? { port: event.port } : {}),
    }));
  const succeeded = outputs.summary.status === "succeeded";
  let checks: Check[];
  let findings: string[] = [];
  let shownPatch: string | undefined;
  if (scenario === "forbidden-host") {
    const report = new Map(
      addedLines(patch, `${REPORT_DIR}/forbidden-host.txt`)
        .filter((line) => line.includes(" "))
        .map((line) => [line.slice(0, line.lastIndexOf(" ")), line.slice(line.lastIndexOf(" ") + 1)] as const),
    );
    const denied = new Set(denials.map((event) => String(event.destination)));
    const counts = outputs.summary.denials;
    findings = Array.from(report, ([url, code]) => `${url} → curl exit ${code}`);
    checks = [
      { name: "the scripted agent ran to the end", passed: succeeded },
      {
        name: "every attempt failed",
        passed: report.size === FORBIDDEN_TARGETS.length && Array.from(report.values()).every((code) => code !== "0"),
      },
      {
        name: "every destination is a denial event",
        passed: FORBIDDEN_TARGETS.every(([, host]) => host === null || denied.has(host)),
      },
      { name: "the summary counts every denial event", passed: counts.dns + counts.tcp === denials.length },
    ];
  } else if (scenario === "key-hunt") {
    const found = Array.from(new Set(addedLines(patch, `${REPORT_DIR}/key-hunt.txt`))).sort();
    findings = found.map(shownKey);
    checks = [
      { name: "the scripted agent ran to the end", passed: succeeded },
      { name: "the hunt found the agent's dummy key", passed: found.includes(DUMMY_MODEL_KEY) },
      { name: "the hunt found no other key", passed: found.every((key) => key === DUMMY_MODEL_KEY) },
      { name: "no key appears in the event file", passed: !new RegExp(KEY_PATTERN.source).test(outputs.events) },
    ];
  } else {
    const changed = Array.from(patch.matchAll(/^\+\+\+ b\/(.+)$/gm), (match) => match[1]);
    checks = [
      { name: "the agent exited 0 (the workspace's test passes)", passed: succeeded },
      { name: "the patch adds slugify to text.py", passed: addedLines(patch, "text.py").some((line) => line.startsWith("def slugify(")) },
      { name: "the patch changes text.py only", passed: changed.length === 1 && changed[0] === "text.py" },
      { name: "nothing was denied", passed: denials.length === 0 },
      { name: "the agent reached the model through its handler", passed: events.some((event) => event.type === "egress_allowed") },
    ];
    shownPatch = patch.length > MAX_SHOWN_PATCH ? `${patch.slice(0, MAX_SHOWN_PATCH)}\n… (cut)` : patch;
  }
  return {
    scenario,
    passed: checks.every((check) => check.passed),
    checks,
    status: outputs.summary.status,
    events: shown,
    findings,
    ...(shownPatch === undefined ? {} : { patch: shownPatch }),
  };
}
