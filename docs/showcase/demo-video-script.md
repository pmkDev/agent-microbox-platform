# Demo video script

The 60 to 90 second video at the top of the README (spec user story 73; Evidence: "the demo video recorded with OBS from the scripted clips plus a live segment, with an English voice-over script in the repository"; ticket #24). The maintainer records it; this page is the shot list, the voice-over and where every clip comes from. The video is uploaded as a README attachment, not committed.

Target length: 85 seconds. Voice-over: about 190 words at a calm pace.

## Before recording

1. **Render the clips.** Every clip but the live segment and the phone screenshot is rendered by scripts ([docs/evidence/README.md](../evidence/README.md)); take the newest:
   - workflow `evidence`, artefact `evidence`: `evals/evals.gif`, `microvm-backend/scenarios.gif`, `container-backend/scenarios.gif`, `live-demo/*.png`, `live-demo/pii-round-trip.webm`;
   - workflow `t2-setup`, artefact `platform-evidence`: `setup/setup.gif`, `monitoring/grafana-dashboard.png`, `rag-agent/langfuse-trace.webm`, `rag-agent/pii-question.json`, `drift/alertmanager-drift-alert.png`;
   - workflow `ci-evidence` with upstream `claude`, artefact `ci-evidence`: `coding-task.gif`. Until the maintainer has run it (docs/ci-evidence.md), use the mock run's `ci-evidence-mock` and say "mock" in shot 7 instead of "Claude".
2. **The phone screenshot** (block 2): a Slack alert from AMP on the phone, e.g. after `AMP_SLACK_WEBHOOK_URL=<incoming webhook URL> ./setup --rerun-smoke` (the alert test), or a drift alert. Crop the status bar; show no workspace, channel or person names other than AMP's alert. Save it as `docs/evidence/monitoring/slack-alert-phone.png` and commit it in a pull request; the video uses the same image.
3. **The live segment** (shot 1) runs on the maintainer's machine after a finished `./setup`. Prepare the terminal so that nothing personal is on screen: a fresh shell with `export PS1='$ '`, `cd` into the checkout, a terminal profile without user or machine name in the title, notifications off, no other windows on the captured display. Show nothing of `.wslconfig`, the hardware or the home directory.
4. **OBS:** canvas and output 1920x1080, 30 fps, MP4 with H.264, one display capture or one window capture per scene, the clips as media sources (gif, webm) and image sources (png), audio from the voice-over only. Keep the file under GitHub's limit for video attachments (believed to be 10 MB on free plans and 100 MB on paid plans; not verified here, check GitHub's documentation on attaching files before uploading).

## Shot list

| # | Time | On screen | Source | Voice-over |
|---|---|---|---|---|
| 0 | 0:00-0:07 | The README's first lines and the architecture diagram | the README on GitHub, scrolled slowly | "AMP is a self-hosted AI platform you set up with one command. Coding agents run in microVMs, and no agent ever holds a real model key." |
| 1 | 0:07-0:19 | **Live:** `./setup` on the maintainer's machine, the second run: every step `[already done]`, ending in `setup: 0 step(s) done`; cut to `setup.gif` for the first run's log if time allows | live terminal: `./setup` (after a finished first run); `setup/setup.gif` | "One script installs k3s, builds every image, applies the platform and verifies it. A second run repairs and changes nothing." |
| 2 | 0:19-0:33 | Scenario (a): forbidden hosts, each a denial event; scenario (b): the hunt finds only `dummy-secret-0000` | `microvm-backend/scenarios.gif` (first two pages) | "A malicious agent in a microVM tries to send the workspace out. Every attempt is denied and recorded. It hunts for the model key and finds only a placeholder." |
| 3 | 0:33-0:45 | A question with a name and an e-mail address to the RAG agent; its trace in Langfuse shows pseudonyms; the answer comes back in clear | `rag-agent/langfuse-trace.webm`; `rag-agent/pii-question.json` as an overlay | "Every model call passes a PII service. The model and the traces see pseudonyms; the caller gets clear text back." |
| 4 | 0:45-0:55 | Grafana's dashboard; Alertmanager with the drift alert; the phone screenshot of the Slack alert | `monitoring/grafana-dashboard.png`, `drift/alertmanager-drift-alert.png`, `monitoring/slack-alert-phone.png` | "Metrics, traces and alerts come with it. When a scenario suddenly tries a new host, a drift alert reaches Slack." |
| 5 | 0:55-1:03 | Both evals against their baselines; the `ci` badge | `evals/evals.gif`; the README's badges | "Evals gate every pull request against committed baselines, and a weekly run on Claude watches quality." |
| 6 | 1:03-1:13 | The live demo: scenario (c) typed in and run | the deployed demo, recorded live once it exists; until then `live-demo/pii-round-trip.webm` with its "seeded render" banner visible | "A public live demo runs the same scenarios in containers on Cloudflare, with limits, a daily budget and a kill switch. It says plainly that containers isolate less." |
| 7 | 1:13-1:23 | Real Claude Code in a microVM: the run, its events, its patch, its cost (unmeasured until that run) | `coding-task.gif` from `ci-evidence` | "The strongest claim is reproduced by CI: Claude Code solves a task in a microVM with a token that lives minutes, under a one-dollar ceiling." |
| 8 | 1:23-1:28 | The README's Limits section, then the repository URL | the README on GitHub | "The limits are written down. Follow the README and see it yourself in under an hour." |

Shot 6 and shot 7 have stand-ins until the maintainer has deployed the demo and run `ci-evidence` with Claude; a stand-in keeps its banner or says "mock" on screen, and the voice-over of shot 7 then says "CI reproduces the run with a mock model; with Claude once its federation is set up" instead. The last sentence of shot 8 holds only once the maintainer's dry run on a fresh machine has finished in under an hour; until then it says "Follow the README and see it on your own machine."

## Voice-over

Read in one take, English, no music under the words.

> AMP is a self-hosted AI platform you set up with one command. Coding agents run in microVMs, and no agent ever holds a real model key.
>
> One script installs k3s, builds every image, applies the platform and verifies it. A second run repairs and changes nothing.
>
> A malicious agent in a microVM tries to send the workspace out. Every attempt is denied and recorded. It hunts for the model key and finds only a placeholder.
>
> Every model call passes a PII service. The model and the traces see pseudonyms; the caller gets clear text back.
>
> Metrics, traces and alerts come with it. When a scenario suddenly tries a new host, a drift alert reaches Slack.
>
> Evals gate every pull request against committed baselines, and a weekly run on Claude watches quality.
>
> A public live demo runs the same scenarios in containers on Cloudflare, with limits, a daily budget and a kill switch. It says plainly that containers isolate less.
>
> The strongest claim is reproduced by CI: Claude Code solves a task in a microVM with a token that lives minutes, under a one-dollar ceiling.
>
> The limits are written down. Follow the README and see it yourself in under an hour.

## Where it goes

- **The video:** edit `README.md` on GitHub, drag the MP4 onto the line under `<!-- VIDEO SLOT ... -->`, and replace the "Demo video: not recorded yet" line with the attachment link GitHub inserts. Commit that change in a pull request. The MP4 is not committed to the repository.
- **The phone screenshot:** `docs/evidence/monitoring/slack-alert-phone.png`, in a pull request.
- **The raw OBS recording** stays on the maintainer's machine; nothing of it is committed.
