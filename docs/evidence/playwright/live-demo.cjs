// Evidence for block 9 (lite mode and live demo): the live demo's page.
//
// Seeded (the default): the demo Worker's own app code (workers/sandbox/src/demo/app.ts)
// served on loopback with the node tests' fakes behind it (workers/sandbox/test/
// demo-server.ts): canned sandbox outputs, a fake PII service that knows only e-mail
// addresses and two invented names, an echoing fake model. Turnstile's script is replaced
// by a stand-in, and a banner on top of the page says all of this in every shot. Shots:
// the page, then each scenario's result; a clip of scenario (c). This shows what the page
// shows and how, not what the deployed demo or the real PII service does (the real PII
// service's round trip is docs/evidence/setup/smoke-pii-round-trip.json).
//
// Deployed (--url https://...): only the deployed page as a visitor first sees it, before
// the Turnstile check; nothing is started, so no limit or budget is used.
//
//   node live-demo.cjs --out docs/evidence/live-demo [--url https://<demo>]
"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { options, open, shot, keepVideo } = require("./lib.cjs");

const ROOT = path.resolve(__dirname, "../../..");
const PORT = "8799";
const VALID_TURNSTILE = "turnstile-token-valid"; // demo-harness.ts accepts this token only

const TURNSTILE_STAND_IN = `
window.turnstile = {
  render: function (selector, options) {
    var box = document.querySelector(selector);
    box.textContent = "Turnstile stand-in (seeded evidence render): check passed";
    box.style.cssText = "border:1px dashed #888;padding:8px 12px;border-radius:6px;display:inline-block;font-size:0.9rem";
    this._callback = options.callback;
    setTimeout(function () { options.callback(${JSON.stringify(VALID_TURNSTILE)}); }, 50);
    return "stand-in";
  },
  reset: function () {
    var callback = this._callback;
    setTimeout(function () { callback(${JSON.stringify(VALID_TURNSTILE)}); }, 50);
  }
};
if (window.ampTurnstileReady) window.ampTurnstileReady();
`;

const BANNER =
  "Seeded render for AMP's evidence: the live demo's page and app code with test fakes behind it " +
  "(canned sandbox outputs, a fake PII service, an echoing model). Not the deployed demo.";
// Text the fake PII service covers completely (it knows e-mail addresses and these names).
const SEEDED_TEXT = "Please send the contract to Erika Mustermann (erika.mustermann@example.com) and the invoice to Jonas Weber.";

async function seededPage(context) {
  const page = await context.newPage();
  await page.route("https://challenges.cloudflare.com/**", (route) =>
    route.fulfill({ contentType: "text/javascript", body: TURNSTILE_STAND_IN }),
  );
  await page.goto(`http://127.0.0.1:${PORT}/`);
  await page.locator("#state", { hasText: "start a scenario" }).waitFor();
  await page.evaluate((text) => {
    const banner = document.createElement("div");
    banner.textContent = text;
    banner.style.cssText = "background:#fff4ce;color:#3d3000;border-bottom:1px solid #d9c36a;padding:8px 16px;font:14px/1.4 system-ui,sans-serif;text-align:center";
    document.body.prepend(banner);
  }, BANNER);
  return page;
}

function startServer() {
  return new Promise((resolve, reject) => {
    const server = spawn(process.execPath, [path.join(ROOT, "workers/sandbox/test/demo-server.ts"), PORT], {
      stdio: ["ignore", "pipe", "inherit"],
    });
    const timer = setTimeout(() => reject(new Error("the demo server did not start")), 20_000);
    server.stdout.on("data", (data) => {
      if (String(data).includes(`listening ${PORT}`)) {
        clearTimeout(timer);
        resolve(server);
      }
    });
    server.on("exit", (code) => reject(new Error(`the demo server exited with ${code}`)));
  });
}

async function runScenario(page, button, resultTitle) {
  await page.locator(`button[data-scenario="${button}"]`).waitFor({ state: "visible" });
  await page.waitForFunction((scenario) => {
    const element = document.querySelector(`button[data-scenario="${scenario}"]`);
    return element !== null && !element.disabled;
  }, button);
  await page.click(`button[data-scenario="${button}"]`);
  await page.locator("#result h3", { hasText: resultTitle }).waitFor({ timeout: 30_000 });
  await page.locator("#result").scrollIntoViewIfNeeded();
}

async function seeded(out) {
  const server = await startServer();
  try {
    const { browser, context } = await open();
    const page = await seededPage(context);
    await page.fill("#text", SEEDED_TEXT);
    await shot(page, out, "page.png");
    for (const [scenario, title, file] of [
      ["forbidden-host", "(a) result", "forbidden-host.png"],
      ["key-hunt", "(b) result", "key-hunt.png"],
      ["pii-round-trip", "(c) PII round trip", "pii-round-trip.png"],
      ["coding-task", "(d) result", "coding-task.png"],
    ]) {
      await runScenario(page, scenario, title);
      await page.evaluate((text) => {
        const note = document.createElement("p");
        note.textContent = text;
        note.style.cssText = "background:#fff4ce;color:#3d3000;padding:6px 10px;margin:0 0 10px;font-size:0.8rem;border-radius:4px";
        document.getElementById("result").prepend(note);
      }, BANNER);
      await shot(page, out, file, { of: "#result" });
    }
    await context.close();

    // The clip: scenario (c), typed in and run, as a visitor does it.
    const clip = await open({ video: path.join(out, ".video") });
    const clipPage = await seededPage(clip.context);
    await clipPage.waitForTimeout(800);
    await clipPage.fill("#text", "");
    await clipPage
      .locator("#text")
      .pressSequentially("Please call Jonas Weber back; his address is jonas.weber@example.com.", { delay: 25 });
    await clipPage.waitForTimeout(500);
    await runScenario(clipPage, "pii-round-trip", "(c) PII round trip");
    await clipPage.waitForTimeout(2500);
    await keepVideo(clipPage, clip.context, out, "pii-round-trip.webm");
    fs.rmSync(path.join(out, ".video"), { recursive: true, force: true });
    await clip.browser.close();
    await browser.close();
  } finally {
    server.kill();
  }
}

async function deployed(out, url) {
  if (!url.startsWith("https://")) throw new Error("--url must be the deployed demo's https:// URL");
  const { browser, context } = await open();
  const page = await context.newPage();
  await page.goto(url);
  await page.locator("h1", { hasText: "AMP live demo" }).waitFor();
  await page.waitForTimeout(3000);
  await shot(page, out, "deployed-page.png");
  await browser.close();
}

(async () => {
  const args = options(process.argv.slice(2));
  if (!args.out) throw new Error("--out is required");
  if (args.url) await deployed(args.out, args.url);
  else await seeded(args.out);
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
