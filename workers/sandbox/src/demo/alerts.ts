// The live demo's alerts (spec, Drift and alerts: "a scheduled Cloudflare Worker alerts on
// spend and kill-switch trips"): the Worker's cron trigger reads the kill switch, asks the
// gate which alerts are due and posts them to Slack through an incoming webhook. Without
// a webhook the alerts are logged as a notice instead and the demo runs on. Pure: the node
// tests check it with fakes.

import type { Alert } from "./gate.ts";
import { type FlagStore, readKillSwitch } from "./flags.ts";
import type { Fetch } from "./turnstile.ts";

export interface AlertDeps {
  flags: FlagStore;
  /** Marks the due alerts as sent and returns them (Gate.alerts), then sweeps old state. */
  dueAlerts(killSwitch: { on: boolean; reason: string | null }): Promise<Alert[]>;
  slackWebhookUrl?: string | undefined;
  fetch: Fetch;
}

/** Post what is due; returns how many alerts were posted. */
export async function runAlerts(deps: AlertDeps): Promise<number> {
  const killSwitch = await readKillSwitch(deps.flags);
  const due = await deps.dueAlerts(killSwitch);
  if (due.length === 0) return 0;
  const url = deps.slackWebhookUrl;
  if (url === undefined || !url.startsWith("https://hooks.slack.com/")) {
    console.warn({ event: "amp-demo.alerts.unconfigured", due: due.map((alert) => alert.key) });
    return 0;
  }
  let posted = 0;
  for (const alert of due) {
    try {
      const answer = await deps.fetch(
        new Request(url, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ text: alert.text }),
        }),
      );
      if (answer.ok) posted++;
      else console.warn({ event: "amp-demo.alerts.refused", status: answer.status, alert: alert.key });
    } catch {
      console.warn({ event: "amp-demo.alerts.failed", alert: alert.key });
    }
  }
  return posted;
}
