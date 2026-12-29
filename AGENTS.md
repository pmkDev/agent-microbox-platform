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
- Commits made in the maintainer's agent sessions have the author `Philipp Koulen <4198905+pmkDev@users.noreply.github.com>` (outside contributors keep their own). Set only the author, e.g. with `git commit --author=...`: leave the preconfigured committer and signing settings alone, because the ruleset needs them. Keep the `Co-Authored-By` and `Claude-Session` trailers.
- Tests first at agreed seams (`/tdd`). Security behaviour is proven by a test, never by a comment.
- A test that needs KVM fails when KVM is missing. Never skip it, never mark it ignored to get green.
- New services are written in Python. agent-microbox stays in Rust and is consumed as a pinned, signed release.
- Real secrets never live in the repo, and never in a file, a Secret or an environment variable on the developer machine or in WSL2. Use obvious dummies (`dummy-secret-0000`) in tests, fixtures and local config. Real values are injected at deploy time, only into the key proxy. A local cluster may hold a real credential in two cases only, both switched on by its user: the short-lived token of `deploy/upstream.sh claude`, in the memory of the key proxy's pod only, and the user's own API key of `deploy/upstream.sh claude-key`, in the Secret `amp/amp-own-api-key` only ([ADR-0006](docs/adr/0006-no-real-credential-on-developer-machine.md), [docs/real-claude.md](docs/real-claude.md)).
- No new dependency without a reason in the PR description.
- Update the affected doc in the same PR as the behaviour change.
- Do not modify `.github/workflows/` unless the ticket explicitly asks for it.

## Work packages

Anyone reading the repository later must be able to follow how a feature came about: from the spec to its tickets, and from each ticket to its pull request.

- One ticket, one PR, directly against `main`. No integration branch and no collective PR that brings in several tickets at once.
- A feature starts as a spec, split into sub-issues. Cut each ticket by what it delivers, not by a number of lines: it is one piece of behaviour that can be reviewed and reverted on its own.
- The PR body fills in the [pull request template](docs/pull_request_template.md) and names its ticket (`Closes #<n>`); the ticket links to its spec.
- Fix findings that come up along the way in the same PR when they belong to the change, and list them in the description. A finding that is a topic of its own gets its own issue.
- A bug fix has two commits: first the regression test, which fails, then the fix. `main` gets one squashed commit per PR, so this proof stays readable in the PR.
- Do not stack PRs. When a ticket builds on another one, wait until that one is merged.

## Commands

Python is a uv workspace: shared libraries and services are members under `packages/` (`packages/amp-common` holds shared helpers). Rust is a Cargo workspace under `crates/` (`crates/amp-secret` holds the secret type for the credential path, `crates/amp-hop` what the key proxy, the token refresher and the forwarder share). Each service has a `Dockerfile` next to it; `deploy/` holds the Helm charts, `deploy/helmfile.yaml` and what `./setup` and `./teardown` share ([docs/setup.md](docs/setup.md)).

```sh
# Python
uv sync --locked --all-packages               # install the workspace and dev tools
uv run --locked ruff check                    # lint
uv run --locked ruff format --check           # format check (ruff format to fix)
uv run --locked pyright                       # types (strict)
uv run --locked pytest                        # T1 tests
uv run --locked amp eval pii                  # PII eval against its committed baseline
uv run --locked amp eval rag                  # RAG eval against its committed baseline
uv run --locked amp evidence list             # every building block's evidence (docs/evidence/README.md)
uv run --locked amp evidence render <block>   # re-render it (VHS, Playwright in pinned images)
uv run --locked amp evidence index            # rewrite docs/evidence/README.md from the catalog

# Rust
cargo fmt --all --check                       # format check (cargo fmt to fix)
cargo clippy --locked --all-targets -- -D warnings   # lint
cargo test --locked                           # T1 tests

# Scripts
git ls-files -z -- '*.sh' setup teardown | xargs -0 --no-run-if-empty shellcheck

# Platform (T2: needs Docker, sudo and systemd, or a running k3s)
./setup --non-interactive --mode lite         # k3s, images, one helmfile apply, smoke test
./teardown --non-interactive                  # removes everything setup created
deploy/upstream.sh [claude|claude-key|mock|identity]  # which model answers; claude and claude-key cost money (docs/real-claude.md)

# Supply chain
cargo deny --locked check                     # advisories, licenses, sources (deny.toml)
uv export --locked --all-packages --all-groups --no-emit-workspace \
  --format requirements.txt --output-file /tmp/amp-requirements.txt
uv run --locked pip-audit --strict --disable-pip --require-hashes \
  --requirement /tmp/amp-requirements.txt     # known vulnerabilities in uv.lock
uv run --locked zizmor .                      # security holes in the workflows (with GH_TOKEN also advisories)
```

CI (`.github/workflows/ci.yml`) runs all of these except the platform lines on every pull request and on every push to `main`, as every check does: a branch without a pull request gets no CI, and only the slow T2 checks can be started on it by hand (`workflow_dispatch`); `.github/workflows/code-scanning.yml` runs zizmor, and CodeQL, whose findings are on the Security tab and, for a pull request, in the check `CodeQL`; `.github/workflows/t2-setup.yml` runs `./setup` and `./teardown` on a GitHub-hosted runner. `.github/workflows/images.yml` builds every AMP image and is the only workflow that scans them, with Grype (`.github/t2/scan-images.sh`), on every pull request and on every push to `main`: a HIGH or CRITICAL vulnerability with a fix fails it, unless `.github/image-scan-ignore.json` ignores it with a reason. Its job `images` is the required check for all of them. On a push to `main` only, it publishes the scanned images to GHCR (`ghcr.io/pmkdev/amp-<name>`, by digest), signed keyless with cosign, with SBOM and provenance attestations ([docs/setup.md](docs/setup.md#published-images)). A new Dockerfile joins its matrix. A pull request into `main` that changes only text and images skips the platform runs of `setup-teardown` and `microvm-backend`; both checks still report. Text and images are: Markdown in the root; Markdown and images (`.gif`, `.jpeg`, `.jpg`, `.png`, `.svg`, `.webp`) under `docs/`; `LICENSE`, `renovate.json`, `.github/FUNDING.yml`, `.github/pull_request_template.md` and `.github/PULL_REQUEST_TEMPLATE.md`; `.md` and `.yml` files directly in `.github/ISSUE_TEMPLATE/`; `.md` files directly in `.github/PULL_REQUEST_TEMPLATE/`. A link or a submodule never counts. `.github/t2/changes.py` decides, and any doubt runs everything. `.github/workflows/evidence.yml` re-renders the evidence that needs no platform (evals, scenario recordings, the live demo's page) when it or its sources change; `t2-setup` renders the platform's (setup recording, monitoring, trace, PII and drift shots) on `main` and on pull requests that touch the files listed in `.github/t2/changes.py`, text and images aside. A change to a block's behaviour updates its evidence in the same PR: re-render it and copy the changed files from the workflow's artefact.

## Pins

Everything is pinned: `Cargo.lock`, `uv.lock`, the Rust toolchain (`rust-toolchain.toml`, which the Dockerfiles' Rust image and `.amp.toml` must match; for `.amp.toml` agent-microbox must have released that version, see [docs/own-repository.md](docs/own-repository.md#what-the-checks-leave-out)), exact dev-tool versions, image digests, chart versions, and GitHub Actions by full commit SHA with the version as a comment. Renovate (`renovate.json`) proposes updates after a minimum release age of 3 days; its vulnerability alerts wait for none. A plain-text pin (k3s, microbox, `msb`, spaCy models, Ollama model tag, CI tool versions) sits on the line below a comment that tells Renovate where to look:

```sh
# renovate: datasource=github-releases depName=k3s-io/k3s
K3S_VERSION="v1.34.2+k3s1"
```

Add ` versioning=<scheme>` to the comment when the version is not semver-like. Renovate reads these pins in `setup`, `teardown`, `*.sh`, `*.yml`/`*.yaml`, `Dockerfile*`, `*.env` and `rust-toolchain.toml` (the tools `./setup` installs are in `deploy/pins.env`, each with its SHA-256, which a bump must update by hand). When you add or raise a pin, pick a release at least 3 days old. The one exception is a pin that fixes a known vulnerability: it may be younger, its commit and PR say so and name the advisories (CVE, GHSA or DSA IDs), and a dated comment next to the pin says why it is younger. Such a pin is reviewed like any other; on the credential path it never automerges.

## Agent skills

### Issue tracker

Tickets are GitHub issues in `pmkDev/agent-microbox-platform`; specs live in `docs/spec/` and the spec issue only links to them. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
