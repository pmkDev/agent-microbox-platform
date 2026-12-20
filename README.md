# AMP: Agent Microbox Platform

A self-hosted AI platform you can set up with one command: a RAG agent with evals, tracing and PII redaction, plus coding agents in microVMs with deny-by-default egress.

AMP is built on [agent-microbox](https://github.com/pmkDev/agent-microbox), which runs coding agents inside microVMs with the box as the only security boundary. AMP adds the parts you need to operate AI features in production: a PII service, a key proxy, rate limits, a sandbox service, evals with a CI gate, tracing, and drift alerts.

> **Status:** early. `./setup` installs k3s, the model path (mock model, key proxy, PII service), the RAG agent and the sandbox service on its fake backend, and monitoring (Langfuse for traces, Prometheus and Grafana for metrics, Alertmanager to Slack, behavioral drift alerts per scenario over its last 50 runs), and verifies them with a PII round trip and an alert test; microVMs come next. There are no behavioral drift alerts while the machine is off, and none for a scenario before it has run 21 times ([limits](docs/limits.md#monitoring-limits)). See [docs/setup.md](docs/setup.md).

```sh
./setup       # Windows 11 with WSL2, or x86_64 Linux; no API key needed
./teardown    # removes everything setup created
```

## Live demo

A public live demo runs lite mode on Cloudflare: four fixed scenarios started by buttons, (a) a malicious agent blocked at forbidden hosts, (b) a key hunt that finds only a placeholder, (c) your text through the PII service and Claude Haiku 5.5, (d) an agent solving a small coding task. **It runs containers, not microVMs: containers isolate less** ([limits](docs/limits.md#live-demo-limits)). It has per-visitor limits behind Turnstile, at most two sandboxes at once, a $1 daily model budget and a kill switch that trips itself; scenario (c) stores none of your text. It is deployed from CI only ([docs/live-demo.md](docs/live-demo.md)); its URL and a public trace are linked here once the owner has set it up.

## Evidence from CI

Real-Claude evidence of full mode comes from CI, never from a developer machine: a weekly workflow on a GitHub-hosted KVM runner sets up k3s, runs scenario (d) with Claude Code on Claude Haiku 5.5 in a microVM through the key proxy with a short-lived federated token, and attaches the recording, the run's event file and its patch; no long-lived model key exists ([docs/ci-evidence.md](docs/ci-evidence.md)). It runs once the owner has set up its federation rule.

## Documentation

- [Spec](docs/spec/)
- [Setup and teardown](docs/setup.md)
- [Limits](docs/limits.md)
- [Live demo](docs/live-demo.md)
- [CI evidence: real Claude in full mode](docs/ci-evidence.md)
- [Decision records](docs/adr/)
- [Instructions for coding agents](AGENTS.md)

## About the name

AMP stands for Agent Microbox Platform. It is an independent personal project. It is not affiliated with Microbox GmbH, and it is not related to the Amp coding agent.

## License

Apache-2.0, see [LICENSE](LICENSE).
