// The browser of test_evidence_shots.py: opens a page as the evidence scripts do, waits until
// it has settled and takes the shot.
//
//   node settled_page.cjs '{"url": "<the page>", "ms": <how long it may take to get quiet>}'
"use strict";

const { open, settled } = require("../../../docs/evidence/playwright/lib.cjs");

(async () => {
  const { url, ms } = JSON.parse(process.argv[2]);
  const { browser, context } = await open();
  try {
    const page = await context.newPage();
    await page.goto(url);
    await settled(page, ms);
    console.log(`text: ${await page.locator("p").textContent()}`);
    console.log(`shot: ${(await page.screenshot({ fullPage: true })).length} bytes`);
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
