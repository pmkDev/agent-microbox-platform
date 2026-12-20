// The live demo's app (src/demo/app.ts) served on loopback over HTTP with the harness's
// fakes (demo-harness.ts) behind it: no Cloudflare, no sandbox, no PII container, no
// model, no Turnstile, no Langfuse. It exists for the evidence shots of the page
// (docs/evidence/playwright/live-demo.cjs, docs/evidence/README.md), never for a
// deployment. The sandbox runs return the harness's canned outputs, and scenario (c)
// goes through the harness's fake PII service and an echoing fake model.
//
//   node test/demo-server.ts [port]        # default 8799; prints "listening <port>"

import { createServer } from "node:http";
import { harness } from "./demo-harness.ts";

const port = Number(process.argv[2] ?? "8799");
const demo = harness();

const server = createServer((incoming, outgoing) => {
  const chunks: Buffer[] = [];
  incoming.on("data", (chunk: Buffer) => chunks.push(chunk));
  incoming.on("end", () => {
    void (async () => {
      const method = incoming.method ?? "GET";
      const path = new URL(incoming.url ?? "/", "http://127.0.0.1").pathname;
      const text = Buffer.concat(chunks).toString("utf8");
      try {
        // A poll runs every run's alarm once, as DemoRun's alarm would between polls.
        if (method === "GET" && path.startsWith("/api/runs/")) await demo.step();
        const answer = await demo.request(method, path, text === "" ? undefined : JSON.parse(text));
        outgoing.writeHead(answer.status, Object.fromEntries(answer.headers));
        outgoing.end(Buffer.from(await answer.arrayBuffer()));
      } catch (error) {
        outgoing.writeHead(404, { "content-type": "text/plain" });
        outgoing.end(String(error));
      }
    })();
  });
});

server.listen(port, "127.0.0.1", () => {
  console.log(`listening ${port}`);
});
