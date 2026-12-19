# agent-microbox-platform: instructions for coding agents

AMP (Agent Microbox Platform) is a self-hosted AI platform on k3s. It runs a RAG agent with evals, tracing and PII redaction, and it runs coding agents in microVMs through [agent-microbox](https://github.com/pmkDev/agent-microbox). Each building block ships its own evidence: recordings, screenshots and eval results.

## Read first

1. [GLOSSARY.md](GLOSSARY.md): use these terms in code, tests, issues and docs.
2. [docs/adr/](docs/adr/): decisions already made. Surface conflicts explicitly; do not silently override.
3. The current spec under [docs/spec/](docs/spec/).
4. For anything that touches the box: agent-microbox's `SECURITY_INVARIANTS.md` and its ADRs. AMP never weakens them; a change it needs there goes through a PR in agent-microbox.

## Working rules

- Everything is in English: code, comments, docs, issues, ADRs and commit messages.
- Work on a branch, open a PR against `main`. Never push to `main` directly.
- Tests first at agreed seams (`/tdd`). Security behaviour is proven by a test, never by a comment.
- A test that needs KVM fails when KVM is missing. Never skip it, never mark it ignored to get green.
- New services are written in Python. agent-microbox stays in Rust and is consumed as a pinned, signed release.
- Real secrets never live in the repo, on the developer machine or in WSL2. Use obvious dummies (`dummy-secret-0000`) in tests, fixtures and local config. Real values are injected at deploy time, only into the key proxy.
- No new dependency without a reason in the PR description.
- Update the affected doc in the same PR as the behaviour change.
- Do not modify `.github/workflows/` unless the ticket explicitly asks for it.

## Commands

None yet. The spec defines the setup (`./setup`, `./teardown`) and the test commands.

## Agent skills

### Issue tracker

Tickets are GitHub issues in `pmkDev/agent-microbox-platform`; specs live in `docs/spec/` and the spec issue only links to them. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
