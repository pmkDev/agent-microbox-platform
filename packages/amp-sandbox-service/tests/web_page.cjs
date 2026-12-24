// The browser of test_web_page.py: opens each page it is given and lets it send each
// attempt to the service. It judges nothing: the test records what reached the service.
//
//   node web_page.cjs '{"pages": {"<name>": {"url", "service"}}, "attempts": {"<name>": {"how", "path", "body"}}}'
//
// Playwright is the pinned image's or this machine's, as for `amp evidence render`.
"use strict";

const { chromium } = require("playwright");

/** Runs in the page: sends one attempt and waits until the browser has its answer. */
async function send({ url, how, body }) {
  if (how === "form") {
    // One field, whose name and value join to the body: name=value.
    const [name, value] = body.split("=");
    const frame = document.createElement("iframe");
    frame.name = "answer";
    document.body.append(frame);
    const form = document.createElement("form");
    Object.assign(form, { method: "POST", action: url, enctype: "text/plain", target: "answer" });
    const field = document.createElement("input");
    Object.assign(field, { type: "hidden", name, value });
    form.append(field);
    document.body.append(form);
    const answered = new Promise((resolve) => frame.addEventListener("load", resolve));
    form.submit();
    await answered;
    frame.remove();
    return;
  }
  const options = {
    get: { mode: "no-cors" },
    text: { method: "POST", mode: "no-cors", body },
    json: { method: "POST", headers: { "content-type": "application/json" }, body },
  }[how];
  // A failed preflight rejects: what counts is what the service saw.
  await fetch(url, options).catch(() => undefined);
}

async function main() {
  const { pages, attempts } = JSON.parse(process.argv[2]);
  const browser = await chromium.launch({
    // Every name of the test's web leads to this machine, as a rebound DNS name does.
    args: ["--host-resolver-rules=MAP page.example 127.0.0.1", "--no-proxy-server"],
  });
  try {
    for (const [pageName, { url, service }] of Object.entries(pages)) {
      const page = await browser.newPage();
      await page.goto(url);
      for (const [name, { how, path, body }] of Object.entries(attempts)) {
        const target = `${service}${path}?attempt=${pageName}/${name}`;
        await page.evaluate(send, { url: target, how, body });
      }
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
