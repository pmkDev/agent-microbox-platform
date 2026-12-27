// Shared by AMP's Playwright evidence scripts (docs/evidence/README.md): one browser, a
// fixed viewport, deviceScaleFactor 2, light colour scheme, en-US, UTC (spec, Evidence:
// "a fixed viewport, deviceScaleFactor: 2 and seeded data"). Run through
// `amp evidence render`, which runs them with the Playwright the pinned image or this
// directory's package-lock.json provides.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");

const VIEWPORT = { width: 1280, height: 800 };

/** Parses `--name value` pairs into an object. */
function options(argv) {
  const parsed = {};
  for (let i = 0; i < argv.length; i += 2) {
    const name = argv[i];
    if (!name.startsWith("--") || argv[i + 1] === undefined) throw new Error(`bad argument: ${name}`);
    parsed[name.slice(2)] = argv[i + 1];
  }
  return parsed;
}

/** A browser context as every evidence shot uses it; `video` is a directory for a clip. */
async function open({ video } = {}) {
  const browser = await chromium.launch();
  const context = await browser.newContext({
    viewport: VIEWPORT,
    deviceScaleFactor: 2,
    colorScheme: "light",
    locale: "en-US",
    timezoneId: "UTC",
    ...(video ? { recordVideo: { dir: video, size: VIEWPORT } } : {}),
  });
  return { browser, context };
}

/**
 * Waits until the page has made no request for half a second, for at most `ms`. Some pages
 * never stop (Langfuse, now and then), and that is no fault of what they show: wait for the
 * shot's content first, with a `waitFor` that fails without it.
 */
async function settled(page, ms = 15_000) {
  try {
    await page.waitForLoadState("networkidle", { timeout: ms });
  } catch (error) {
    if (error.name !== "TimeoutError") throw error;
    console.log(`${new URL(page.url()).pathname} is not quiet after ${ms / 1000} s; going on`);
  }
}

/** A screenshot of the page (or of one element, `of`) into `dir/name`, printed as written. */
async function shot(page, dir, name, { fullPage = true, of } = {}) {
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, name);
  if (of) await page.locator(of).screenshot({ path: file, animations: "disabled" });
  else await page.screenshot({ path: file, fullPage, animations: "disabled" });
  console.log(`wrote ${file}`);
  return file;
}

/** Moves the context's one recorded video to `dir/name` once the context is closed. */
async function keepVideo(page, context, dir, name) {
  const video = page.video();
  await context.close();
  if (video === null) throw new Error("no video was recorded");
  const file = path.join(dir, name);
  await video.saveAs(file);
  await video.delete();
  console.log(`wrote ${file}`);
  return file;
}

module.exports = { VIEWPORT, options, open, settled, shot, keepVideo };
