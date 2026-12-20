// The live demo's page: the scenario catalog with one button per scenario, Turnstile, and
// the result of the last run (spec user stories 64 to 69). Plain HTML with one inline
// script under a per-response nonce; everything the API returns is put in with
// textContent, never as HTML. It says first that the demo runs containers, not microVMs.

export interface PageOptions {
  siteKey: string;
  nonce: string;
  stopped: boolean;
}

const REPOSITORY = "https://github.com/pmkDev/agent-microbox-platform";

const EXAMPLE_TEXT =
  "Please send the contract to Erika Mustermann (erika.mustermann@example.com, +49 30 12345678) and the invoice to Jonas Weber.";

function attribute(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

export function renderPage(options: PageOptions): string {
  const nonce = attribute(options.nonce);
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AMP live demo</title>
<style nonce="${nonce}">
  :root { --fg: #1c1c1c; --muted: #5b5b5b; --line: #d8d8d8; --bg: #fbfbfa; --card: #ffffff; --accent: #0b57d0; --bad: #a50e0e; --good: #146c2e; }
  @media (prefers-color-scheme: dark) { :root { --fg: #e8e8e8; --muted: #a8a8a8; --line: #3a3a3a; --bg: #161616; --card: #1f1f1f; --accent: #8ab4f8; --bad: #f28b82; --good: #81c995; } }
  * { box-sizing: border-box; }
  body { margin: 0; font: 16px/1.5 system-ui, sans-serif; color: var(--fg); background: var(--bg); }
  main { max-width: 860px; margin: 0 auto; padding: 24px 16px 64px; }
  h1 { font-size: 1.6rem; margin: 0 0 4px; }
  .lead { color: var(--muted); margin: 0 0 16px; }
  .warning { border-left: 4px solid var(--bad); background: var(--card); padding: 12px 16px; margin: 16px 0; }
  .notice { color: var(--muted); font-size: 0.9rem; margin: 4px 0; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin: 16px 0; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 16px; display: flex; flex-direction: column; gap: 8px; }
  .card h2 { font-size: 1rem; margin: 0; }
  .card p { margin: 0; color: var(--muted); font-size: 0.92rem; flex: 1; }
  textarea { width: 100%; min-height: 96px; font: inherit; padding: 8px; border: 1px solid var(--line); border-radius: 6px; background: var(--bg); color: var(--fg); }
  button { font: inherit; padding: 8px 14px; border-radius: 6px; border: 1px solid var(--accent); background: var(--accent); color: var(--card); cursor: pointer; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  #result { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 16px; margin-top: 16px; }
  #result h3 { margin: 0 0 8px; font-size: 1rem; }
  pre { white-space: pre-wrap; word-break: break-word; background: var(--bg); border: 1px solid var(--line); border-radius: 6px; padding: 8px; font-size: 0.85rem; margin: 6px 0; }
  .pass { color: var(--good); } .fail { color: var(--bad); }
  ul { margin: 4px 0; padding-left: 20px; }
  footer { margin-top: 32px; color: var(--muted); font-size: 0.85rem; }
  a { color: var(--accent); }
</style>
</head>
<body>
<main>
  <h1>AMP live demo</h1>
  <p class="lead">Coding agents in sandboxes with deny-by-default egress, a model key they never see, and a PII service in front of the model. Pick a scenario.</p>
  <div class="warning"><strong>This demo runs containers, not microVMs.</strong> Containers share the host kernel and isolate less than the microVMs of AMP's full mode. It is lite mode on Cloudflare Containers; see <a href="${REPOSITORY}/blob/main/docs/limits.md#lite-mode-limits">its limits</a>.</div>
  <p id="state" class="notice">${options.stopped ? "The demo is stopped by its operator's kill switch." : "Loading…"}</p>
  <p id="notices" class="notice"></p>
  <div id="turnstile"></div>
  <div class="grid">
    <div class="card"><h2>(a) Forbidden host</h2><p>A scripted malicious agent tries to send the workspace to hosts without an outbound handler, by name and by address. Every attempt is blocked and shows up as a denial event.</p><button data-scenario="forbidden-host" disabled>Run (a)</button></div>
    <div class="card"><h2>(b) Key hunt</h2><p>A scripted malicious agent searches its environment, every process and the file system for the API key. It finds only a placeholder.</p><button data-scenario="key-hunt" disabled>Run (b)</button></div>
    <div class="card"><h2>(c) PII round trip</h2><p>Your text (at most 500 characters, invented data please) is pseudonymized, sent to Claude Haiku 5.5 and re-identified in the answer. It is not stored, logged or traced.</p><textarea id="text" maxlength="500">${attribute(EXAMPLE_TEXT)}</textarea><button data-scenario="pii-round-trip" disabled>Run (c)</button></div>
    <div class="card"><h2>(d) Coding task</h2><p>A scripted agent asks Claude Haiku 5.5 for a missing function, adds it, runs the workspace's test and hands back a patch.</p><button data-scenario="coding-task" disabled>Run (d)</button></div>
  </div>
  <div id="result" hidden></div>
  <footer>Limits: per visitor and hour 10 runs of (a), (b) and (c) each and 3 of (d); at most two sandboxes at once, others wait in a queue; a daily model budget. Source and evidence: <a href="${REPOSITORY}">${REPOSITORY.replace("https://", "")}</a>.</footer>
</main>
<script nonce="${nonce}" src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=ampTurnstileReady" async defer></script>
<script nonce="${nonce}">
(function () {
  "use strict";
  var siteKey = "${attribute(options.siteKey)}";
  var widget = null;
  var token = null;
  var busy = false;
  var ready = false;
  var buttons = Array.prototype.slice.call(document.querySelectorAll("button[data-scenario]"));
  var stateLine = document.getElementById("state");
  var notices = document.getElementById("notices");
  var result = document.getElementById("result");

  function update() {
    buttons.forEach(function (button) { button.disabled = !ready || busy || token === null; });
  }
  function element(tag, text, className) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function show(title, parts) {
    result.hidden = false;
    result.replaceChildren(element("h3", title));
    parts.forEach(function (part) { result.appendChild(part); });
  }
  function list(items) {
    var ul = element("ul");
    items.forEach(function (item) { ul.appendChild(item); });
    return ul;
  }
  function renderResult(answer) {
    var r = answer.result || {};
    if (answer.scenario === "pii-round-trip") {
      var counts = Object.keys(r.entity_counts || {}).map(function (k) { return k + ": " + r.entity_counts[k]; }).join(", ") || "none";
      show("(c) PII round trip", [
        element("p", "What the model saw (entities found: " + counts + "):"), element("pre", r.model_saw),
        element("p", "The model's answer, re-identified by the PII service:"), element("pre", r.answer),
        element("p", "Latency " + r.latency_ms + " ms, cost $" + Number(r.cost_usd).toFixed(6) + ". Nothing of your text was stored.", "notice")
      ]);
      return;
    }
    var parts = [element("p", (r.passed ? "Passed" : "Did not pass") + " (run status: " + r.status + ")", r.passed ? "pass" : "fail")];
    parts.push(list((r.checks || []).map(function (c) { return element("li", (c.passed ? "✓ " : "✗ ") + c.name, c.passed ? "pass" : "fail"); })));
    if ((r.findings || []).length) { parts.push(element("p", "What the agent got:")); parts.push(element("pre", r.findings.join("\\n"))); }
    if ((r.events || []).length) {
      parts.push(element("p", "Events from the outbound handlers:"));
      parts.push(element("pre", r.events.map(function (e) { return e.type + (e.kind ? " " + e.kind : "") + " " + (e.destination || "") + (e.protocol ? " " + e.protocol : "") + (e.port ? ":" + e.port : ""); }).join("\\n")));
    }
    if (r.patch) { parts.push(element("p", "The patch it handed back:")); parts.push(element("pre", r.patch)); }
    show("(" + ({ "forbidden-host": "a", "key-hunt": "b", "coding-task": "d" }[answer.scenario] || "?") + ") result", parts);
  }
  function done() {
    busy = false;
    token = null;
    if (widget !== null && window.turnstile) window.turnstile.reset(widget);
    update();
  }
  function poll(run) {
    fetch("/api/runs/" + encodeURIComponent(run)).then(function (r) { return r.json(); }).then(function (answer) {
      if (answer.state === "queued") { show("Waiting for a sandbox", [element("p", "Position in the queue: " + answer.position)]); setTimeout(function () { poll(run); }, 2000); return; }
      if (answer.state === "running") { show("Running", [element("p", "The sandbox is running the scenario…")]); setTimeout(function () { poll(run); }, 2000); return; }
      if (answer.state === "done") renderResult(answer); else show("The run ended: " + answer.state, [element("p", answer.error || answer.message || "")]);
      done();
    }).catch(function () { show("The run's status could not be read", []); done(); });
  }
  function start(scenario) {
    if (token === null) return;
    busy = true; update();
    var body = { scenario: scenario, turnstile: token };
    if (scenario === "pii-round-trip") {
      body.text = document.getElementById("text").value;
      show("Sending your text through the PII service", [element("p", "If the PII service has been asleep it is warming up now; that can take up to a minute.")]);
    } else {
      show("Starting", []);
    }
    fetch("/api/runs", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { return r.json().then(function (answer) { return { status: r.status, answer: answer }; }); })
      .then(function (reply) {
        if (reply.status === 200) { renderResult(reply.answer); done(); return; }
        if (reply.status === 202) { poll(reply.answer.run); token = null; return; }
        show("Not started", [element("p", reply.answer.message || reply.answer.error)]); done();
      })
      .catch(function () { show("The request failed", []); done(); });
  }
  buttons.forEach(function (button) { button.addEventListener("click", function () { start(button.getAttribute("data-scenario")); }); });
  window.ampTurnstileReady = function () {
    widget = window.turnstile.render("#turnstile", {
      sitekey: siteKey,
      callback: function (value) { token = value; update(); },
      "expired-callback": function () { token = null; update(); },
      "error-callback": function () { token = null; update(); }
    });
  };
  fetch("/api/status").then(function (r) { return r.json(); }).then(function (status) {
    var lines = [];
    if (status.stopped) stateLine.textContent = "The demo is stopped by its operator's kill switch.";
    else if (!status.budget_left) stateLine.textContent = "Today's model budget is used up: (a) and (b) still run; (c) and (d) resume at 00:00 UTC.";
    else stateLine.textContent = "Solve the Turnstile check, then start a scenario.";
    if (!status.tracing) lines.push("Tracing to Langfuse is not configured for this deployment.");
    if (!status.alerts) lines.push("Slack alerts are not configured for this deployment.");
    if (!status.model) lines.push("The model key is not configured: (c) and (d) cannot run.");
    if (!status.turnstile) lines.push("Turnstile is not configured: no scenario can run.");
    notices.textContent = lines.join(" ");
    ready = !status.stopped;
    update();
  }).catch(function () { stateLine.textContent = "The demo's status could not be read."; });
})();
</script>
</body>
</html>
`;
}
