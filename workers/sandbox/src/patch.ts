// What no run may change: agent-microbox's patch rules (its INV-32), for a patch that a
// container hands back. Pure: the node tests check it directly.
//
// The patch comes out of the container, so it can say anything. As in agent-microbox
// (crates/microbox/src/patch.rs) a strict parser reads what `git diff --binary` writes and
// refuses the rest as malformed: git must never apply a section that nothing here has looked at.

import type { EventRecord } from "./events.ts";
import { event } from "./events.ts";

/** agent-microbox's default limit. In full mode a repository's .microbox.toml can set another. */
export const MAX_PATCH_BYTES = 1024 * 1024;

/** So many violations are named, so much of a path: the run's error and event stay readable. */
const MAX_VIOLATIONS = 20;
const MAX_SHOWN = 500;

export interface Violation {
  reason: "too_large" | "git_dir" | "workflow" | "symlink" | "unsupported_mode" | "unsafe_path" | "malformed";
  path?: string;
  detail?: string;
}

/** The rules that `patch` breaks, each with its path once, in the order of the patch: the first
 * MAX_VIOLATIONS of them. */
export function violations(patch: Uint8Array): Violation[] {
  if (patch.length > MAX_PATCH_BYTES) return [{ reason: "too_large", detail: `more than ${MAX_PATCH_BYTES} bytes` }];
  const found = new Map<string, Violation>();
  const add = (reason: Violation["reason"], name: string): void => {
    const path = shown(name);
    found.set(`${reason} ${path}`, { reason, path });
  };
  const lines = new Lines(patch);
  try {
    while (lines.next !== undefined && found.size <= MAX_VIOLATIONS) {
      const { paths, modes } = section(lines);
      for (const path of paths) for (const reason of pathReasons(path)) add(reason, path);
      for (const mode of modes) {
        if (mode === "100644" || mode === "100755") continue;
        for (const path of paths) add(mode === "120000" ? "symlink" : "unsupported_mode", path);
      }
    }
  } catch (error) {
    if (!(error instanceof Malformed)) throw error;
    found.set("malformed", { reason: "malformed", detail: error.message });
  }
  const all = [...found.values()];
  const named = all.slice(0, MAX_VIOLATIONS);
  const last = named.at(-1);
  if (all.length > named.length && last !== undefined) last.detail = "more are not listed";
  return named;
}

function pathReasons(path: string): Violation["reason"][] {
  const parts = path.split("/");
  const reasons: Violation["reason"][] = [];
  if (/[\\\x00-\x1f\x7f]/.test(path) || parts.some((part) => part === "" || part === "." || part === "..")) {
    reasons.push("unsafe_path");
  }
  if (parts.some(meansGitDirectory)) reasons.push("git_dir");
  if (parts[0]?.toLowerCase() === ".github" && parts[1]?.toLowerCase() === "workflows") reasons.push("workflow");
  return reasons;
}

/** `.git` in any case, with the trailing dots and spaces that Windows ignores, or its short name. */
function meansGitDirectory(part: string): boolean {
  return /^(\.git[. ]*|git~1)$/i.test(part);
}

// --- The parser -----------------------------------------------------------------------------
// Its strings hold one byte in each character, because a patch need not be UTF-8.

class Malformed extends Error {}

class Lines {
  readonly #lines: string[];
  #at = 0;

  constructor(bytes: Uint8Array) {
    let text = "";
    for (let at = 0; at < bytes.length; at += 8192) text += String.fromCharCode(...bytes.subarray(at, at + 8192));
    this.#lines = text.split("\n");
    if (this.#lines.at(-1) === "") this.#lines.pop();
  }

  /** The line that comes next, which `take` takes. */
  get next(): string | undefined {
    return this.#lines[this.#at];
  }

  take(): void {
    this.#at += 1;
  }

  malformed(what: string): Malformed {
    return new Malformed(`line ${this.#at + 1}: ${what}`);
  }
}

/** One file of the patch: every path it could mean, and the modes it sets. */
function section(lines: Lines): { paths: string[]; modes: string[] } {
  const paths = headerPaths(lines.next ?? "");
  if (paths.length === 0) throw lines.malformed("expected a `diff --git` header");
  lines.take();
  const modes: string[] = [];
  const seen = new Set<string>();
  for (let line = lines.next; line !== undefined; line = lines.next) {
    const [, kind = "", rest = ""] = /^(new file mode|new mode|deleted file mode|old mode|(?:rename|copy) (?:from|to)|(?:dis)?similarity index|index) (.*)$/s.exec(line) ?? [];
    if (kind === "") break;
    // git writes each once. Many of them would make many pairs of a path and a mode.
    if (seen.has(kind)) throw lines.malformed(`a second \`${kind}\``);
    seen.add(kind);
    if (kind.endsWith("mode")) {
      if (!/^[0-7]{6}$/.test(rest)) throw lines.malformed("bad mode");
      if (kind.startsWith("new")) modes.push(rest);
    } else if (/^(rename|copy)/.test(kind)) {
      paths.push(name(rest, lines));
    } else if (kind === "index") {
      const index = /^[0-9a-f]{1,64}\.\.[0-9a-f]{1,64}(?: ([0-7]{6}))?$/i.exec(rest);
      if (index === null) throw lines.malformed("bad index");
      if (index[1] !== undefined) modes.push(index[1]);
    } else if (!/^(\d\d?|100)%$/.test(rest)) {
      throw lines.malformed("bad similarity index");
    }
    lines.take();
  }
  const line = lines.next;
  if (line?.startsWith("--- ")) paths.push(...text(lines));
  else if (line === "GIT binary patch") binary(lines);
  else if (line !== undefined && !line.startsWith("diff --git ")) throw lines.malformed("unexpected line in a header");
  return { paths, modes };
}

/** The hunks of a text file. Gives the paths that its `---` and `+++` lines name. */
function text(lines: Lines): string[] {
  const paths: string[] = [];
  for (const [marker, prefix] of [["--- ", "a/"], ["+++ ", "b/"]] as const) {
    const line = lines.next;
    if (line?.startsWith(marker) !== true) throw lines.malformed("expected a file name");
    // git ends an unquoted name that has a space with a tab.
    const given = line.slice(marker.length).replace(/\t.*$/s, "");
    if (given !== "/dev/null") {
      const path = name(given, lines);
      if (!path.startsWith(prefix)) throw lines.malformed("a file name without its prefix");
      paths.push(path.slice(prefix.length));
    }
    lines.take();
  }
  if (lines.next?.startsWith("@@ ") !== true) throw lines.malformed("expected a hunk");
  while (lines.next !== undefined && !lines.next.startsWith("diff --git ")) hunk(lines);
  return paths;
}

function hunk(lines: Lines): void {
  const header = /^@@ -\d{1,15}(?:,(\d{1,15}))? \+\d{1,15}(?:,(\d{1,15}))? @@(?: .*)?$/s.exec(lines.next ?? "");
  if (header === null) throw lines.malformed("bad hunk header");
  let before = Number(header[1] ?? 1);
  let after = Number(header[2] ?? 1);
  lines.take();
  let content = false;
  while (before > 0 || after > 0 || lines.next?.startsWith("\\")) {
    const kind = lines.next?.[0];
    if (kind === " " && before > 0 && after > 0) {
      before -= 1;
      after -= 1;
    } else if (kind === "-" && before > 0) before -= 1;
    else if (kind === "+" && after > 0) after -= 1;
    else if (kind !== "\\" || !content) throw lines.malformed("a line that does not fit its hunk");
    content = kind !== "\\";
    lines.take();
  }
}

/** One or two blocks of base85 lines, each ended by an empty one. */
function binary(lines: Lines): void {
  lines.take();
  for (let block = 0; block < 2; block += 1) {
    if (!/^(literal|delta) \d{1,19}$/.test(lines.next ?? "")) {
      if (block === 0) throw lines.malformed("expected binary data");
      break;
    }
    lines.take();
    for (; lines.next !== ""; lines.take()) {
      if (!/^[A-Za-z][0-9A-Za-z!#$%&()*+;<=>?@^_`{|}~-]+$/.test(lines.next ?? "")) throw lines.malformed("bad binary data");
    }
    lines.take();
  }
  if (lines.next !== undefined && !lines.next.startsWith("diff --git ")) throw lines.malformed("unexpected line after binary data");
}

/** Two paths of 4096 bytes, each byte written as \ooo, are shorter. */
const MAX_NAMES = 40_000;
/** More readings of one header than any real path gives. Each costs the Worker a look at all of it. */
const MAX_READINGS = 16;

/** Every old and new path that a `diff --git` header can mean: one with spaces is ambiguous.
 * None when it is no such header, or means too many. */
function headerPaths(line: string): string[] {
  if (!line.startsWith("diff --git ") || line.length > MAX_NAMES) return [];
  const header = line.slice("diff --git ".length);
  const paths: string[] = [];
  const quoted = QUOTED.exec(header);
  const splits = quoted === null ? [...header.matchAll(/ (?="?b\/)/g)].map(({ index }) => index) : [quoted[0].length];
  if (splits.length > MAX_READINGS) return [];
  for (const at of splits) {
    const before = unquoted(header.slice(0, at));
    const after = unquoted(header.slice(at + 1));
    if (header[at] === " " && before?.startsWith("a/") && after?.startsWith("b/")) paths.push(before.slice(2), after.slice(2));
  }
  return paths;
}

function name(given: string, lines: Lines): string {
  const path = unquoted(given);
  if (path === undefined) throw lines.malformed("bad path");
  return path;
}

const QUOTED = /^"(?:[^"\\]|\\[abtnvfr"\\]|\\[0-3][0-7]{2})*"/;
const ESCAPES: Record<string, string> = { a: "\x07", b: "\b", t: "\t", n: "\n", v: "\v", f: "\f", r: "\r" };

/** A name as git writes it, plain or in quotes; undefined when it is neither. */
function unquoted(given: string): string | undefined {
  if (given === "" || given.length > MAX_NAMES) return undefined;
  if (!given.startsWith('"')) return given;
  if (QUOTED.exec(given)?.[0] !== given) return undefined;
  return given
    .slice(1, -1)
    .replace(/\\([0-7]{3}|.)/g, (_, code: string) =>
      code.length === 3 ? String.fromCharCode(Number.parseInt(code, 8)) : (ESCAPES[code] ?? code),
    );
}

function shown(path: string): string {
  const text = new TextDecoder().decode(Uint8Array.from(path.slice(0, MAX_SHOWN), (character) => character.charCodeAt(0)));
  return path.length > MAX_SHOWN ? `${text}…` : text;
}

// --- What a refused patch leaves ------------------------------------------------------------

/** The event, as agent-microbox writes it. */
export function patchRejected(runId: string, found: readonly Violation[], now: Date): EventRecord {
  return event(runId, "patch_rejected", now, { violations: found });
}

/** The run's error, much as agent-microbox words it. */
export function rejection(found: readonly Violation[]): string {
  const parts = found.map(({ reason, path, detail }) =>
    [reason, ...(path === undefined ? [] : [`(${path})`]), ...(detail === undefined ? [] : [`[${detail}]`])].join(" "),
  );
  return `patch rejected: ${parts.join("; ")}`;
}
