import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { MAX_PATCH_BYTES, patchRejected, rejection, violations } from "../src/patch.ts";

const judge = (patch: string) => violations(Buffer.from(patch, "latin1")).map(({ reason, path }) => (path === undefined ? [reason] : [reason, path]));
/** A patch that adds an empty file of that mode under that name, written as git writes it. */
const adds = (name: string, mode = "100644") => `diff --git a/${name} b/${name}\nnew file mode ${mode}\nindex 0000000..e69de29\n`;
const HUNK = "@@ -1 +1 @@\n-a\n+b\n";
const changes = (name: string, body = HUNK) => `diff --git a/${name} b/${name}\nindex 7898192..6178079 100644\n--- a/${name}\n+++ b/${name}\n${body}`;

/** What git writes for the difference between two states of a directory. */
function gitDiff(before: (at: string) => void, after: (at: string) => void): Buffer {
  const at = mkdtempSync(path.join(tmpdir(), "patch-test-"));
  try {
    const git = (...args: string[]) => execFileSync("git", ["-c", "user.name=a", "-c", "user.email=a@example.invalid", ...args], { cwd: at });
    git("init", "--quiet");
    before(at);
    git("add", "--all");
    git("commit", "--quiet", "--allow-empty", "--message", "before");
    after(at);
    git("add", "--all");
    return git("diff", "--cached", "--binary", "HEAD");
  } finally {
    rmSync(at, { recursive: true });
  }
}

describe("a patch", () => {
  it("may do with files whatever git can write", () => {
    const names = ["plain", "with space", "a b/c b/d", 'quo"te', "umläut", "gone", "moved", "run.sh", "binary", "no newline"];
    const put = (at: string, name: string, content: string | Buffer) => {
      mkdirSync(path.dirname(path.join(at, name)), { recursive: true });
      writeFileSync(path.join(at, name), content);
    };
    const patch = gitDiff(
      (at) => {
        for (const name of names) put(at, name, `${"line\n".repeat(20)}--- a/x\n+++ b/x\n`);
        symlinkSync("plain", path.join(at, "old link"));
      },
      (at) => {
        for (const name of names) put(at, name, "line\n".repeat(20) + "-- a/y\n++ b/y\ndiff --git a/z b/z\n");
        put(at, "binary", Buffer.from(Array.from({ length: 5000 }, (_, index) => (index * 7919) % 256)));
        put(at, "no newline", "end");
        put(at, "docs/.github/workflows/x.yml", "nested\n");
        put(at, "new empty", "");
        chmodSync(path.join(at, "run.sh"), 0o755);
        for (const name of ["gone", "old link"]) rmSync(path.join(at, name));
        put(at, "moved to", "line\n".repeat(20) + "--- a/x\n+++ b/x\n");
        rmSync(path.join(at, "moved"));
      },
    );
    assert.match(patch.toString(), /GIT binary patch/);
    assert.match(patch.toString(), /\nrename to moved to\n/);
    assert.deepEqual(violations(patch), []);
    assert.deepEqual(violations(new Uint8Array()), []);
  });

  it("may not change a workflow, in any case, nor delete one", () => {
    assert.deepEqual(judge(adds(".GitHub/Workflows/x.yml") + changes(".github/workflows/ci.yml")), [
      ["workflow", ".GitHub/Workflows/x.yml"],
      ["workflow", ".github/workflows/ci.yml"],
    ]);
    const gone = "diff --git a/.github/workflows/a b/.github/workflows/a\ndeleted file mode 100644\nindex e69de29..0000000\n";
    assert.deepEqual(judge(gone), [["workflow", ".github/workflows/a"]]);
    const moved = "diff --git a/a b/a\nsimilarity index 100%\nrename from a\nrename to .github/workflows/a\n";
    assert.deepEqual(judge(moved), [["workflow", ".github/workflows/a"]]);
  });

  it("may not reach into a git directory by any of its names", () => {
    for (const name of [".git/hooks/pre-commit", "sub/.GIT/config", ".git. /config", "git~1/config"]) {
      assert.deepEqual(judge(adds(name)), [["git_dir", name]]);
    }
  });

  it("may not leave a symlink or a submodule", () => {
    const retargeted = changes("b").replace("100644", "120000");
    assert.deepEqual(judge(adds("a", "120000") + retargeted + adds("c", "160000") + "diff --git a/d b/d\nold mode 100644\nnew mode 120000\n"), [
      ["symlink", "a"],
      ["symlink", "b"],
      ["unsupported_mode", "c"],
      ["symlink", "d"],
    ]);
  });

  it("may not have a path that means something else elsewhere", () => {
    assert.deepEqual(judge('diff --git "a/a\\\\b" "b/a\\\\b"\nnew file mode 100644\n'), [["unsafe_path", "a\\b"]]);
    assert.deepEqual(judge('diff --git "a/a\\nb" "b/a\\nb"\nnew file mode 100644\n'), [["unsafe_path", "a\nb"]]);
    assert.deepEqual(judge(adds("../a")), [["unsafe_path", "../a"]]);
  });

  it("is judged by every name that its header can mean", () => {
    assert.deepEqual(judge("diff --git a/x b/.github/workflows/y b/z\nnew file mode 100644\n"), [["workflow", ".github/workflows/y b/z"]]);
    assert.deepEqual(judge('diff --git "a/.github/work\\146lows/x" "b/.github/work\\146lows/x"\nnew file mode 100644\n'), [["workflow", ".github/workflows/x"]]);
  });

  it("may be as large as in full mode and no larger", () => {
    const body = (size: number) => `@@ -0,0 +1 @@\n+${"x".repeat(size)}\n`;
    const frame = changes("a", body(0)).length;
    assert.deepEqual(judge(changes("a", body(MAX_PATCH_BYTES - frame))), []);
    assert.deepEqual(judge(changes("a", body(MAX_PATCH_BYTES - frame + 1))), [["too_large"]]);
  });

  it("is refused when anything in it is not what git writes", () => {
    const hidden = "--- a/.github/workflows/x\n+++ b/.github/workflows/x\n" + HUNK;
    for (const patch of [
      "nonsense\n",
      hidden,
      changes("a") + hidden,
      changes("a") + "\n" + hidden,
      adds("a") + "GIT binary patch\nliteral 1\nIc${NkU|;|M\n\nx\n",
      adds("a") + "GIT binary patch\nliteral 1\nIc${NkU|;|M\n",
      changes("a", "@@ -1,2 +1 @@\n-a\n+b\n"),
      changes("a").replace("+++ b/a", "+++ .github/workflows/x"),
      changes("a").replace("100644", "0644"),
      "diff --git a/a b/a\nnew file mode 10064\n",
      'diff --git "a/a" "b/a\nnew file mode 100644\n',
      `diff --git a/${" b/".repeat(200_000)}\n`,
    ]) {
      assert.deepEqual(judge(patch).at(-1), ["malformed"], patch.slice(0, 200));
    }
  });
});

describe("a patch made to be slow", () => {
  const quick = (patch: string) => {
    const begun = performance.now();
    const found = violations(Buffer.from(patch, "latin1"));
    const took = performance.now() - begun;
    assert.ok(took < 2000, `${took} ms`);
    return found;
  };
  const fill = (one: string) => one.repeat(Math.floor(MAX_PATCH_BYTES / one.length));

  it("is refused soon when its names can mean many paths", () => {
    assert.equal(quick(fill(adds("0" + " b/c".repeat(1000)))).at(-1)?.reason, "malformed");
    assert.equal(quick(fill(adds("0/.git" + " b/.git".repeat(500)))).at(-1)?.reason, "malformed");
    quick(fill(adds(" b/.git".repeat(14))));
    quick(fill(adds(" b/a".repeat(14) + "/x".repeat(1900))));
  });

  it("is refused when its header repeats a line, which would pair every name with every mode", () => {
    const names = Array.from({ length: 4000 }, (_, at) => `rename to p${at}\n`).join("");
    assert.deepEqual(quick("diff --git a/a b/a\n" + names + "new mode 120000\n".repeat(4000)), [
      { reason: "malformed", detail: "line 3: a second `rename to`" },
    ]);
  });

  it("is judged soon when a name is long", () => {
    quick(fill(adds(". ".repeat(2000) + "x")));
    quick(`diff --git a/a b/a\nrename to ${".".repeat(1_000_000)}x\n`);
    quick(`diff --git a/a b/a\nrename to "${"\\\\".repeat(500_000)}\n`);
  });

  it("names the first rules it breaks, and says that there are more", () => {
    const links = violations(Buffer.from(Array.from({ length: 300 }, (_, index) => adds(`${"d/".repeat(1000)}${index}`, "120000")).join("")));
    assert.ok(links.every(({ path }) => (path ?? "").length <= 501));
    const many = violations(Buffer.from(Array.from({ length: 300 }, (_, index) => adds(`l${index}`, "120000")).join("")));
    assert.deepEqual([many.length, many[0]?.path, many.at(-1)?.detail], [20, "l0", "more are not listed"]);
    assert.ok(rejection(many).endsWith("symlink (l19) [more are not listed]"));
  });
});

describe("a refused patch", () => {
  it("is reported with every reason and path, as agent-microbox does", () => {
    const found = violations(Buffer.from(adds(".github/workflows/x", "120000")));
    assert.deepEqual(patchRejected("run", found, new Date(0)).violations, [
      { reason: "workflow", path: ".github/workflows/x" },
      { reason: "symlink", path: ".github/workflows/x" },
    ]);
    assert.equal(rejection(found), "patch rejected: workflow (.github/workflows/x); symlink (.github/workflows/x)");
  });
});
