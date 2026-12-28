# Contributing

Contributions are welcome, from a typo to a feature. AMP is maintained by one person, so small pull requests with a clear reason get in fastest.

**Found a security hole?** Do not open an issue or a pull request for it. Report it privately, as [SECURITY.md](SECURITY.md) describes.

## Before you start

1. **Open an issue first,** or comment on an open one, and wait for an answer before you put work into it. A typo or a broken link needs no issue.
2. **One topic per pull request.** Everything in the diff serves what the title says. Other things you find on the way get their own issue.
3. **Read [AGENTS.md](AGENTS.md).** It has the rules, commands and conventions for people and coding agents alike; [GLOSSARY.md](GLOSSARY.md) has the terms.

## The pull request

- **Show that it works.** A bug fix starts with a commit whose test fails, and the next commit fixes it. New behaviour comes with a test.
- **Fill in the [template](docs/pull_request_template.md):** what changes, the evidence, and what could go wrong. Name the issue (`Closes #<n>`).
- **Run the checks** before you push:

  ```sh
  uv sync --locked --all-packages
  uv run --locked ruff check && uv run --locked ruff format --check && uv run --locked pyright
  uv run --locked pytest
  cargo fmt --all --check && cargo clippy --locked --all-targets -- -D warnings && cargo test --locked
  ```

  You need neither KVM nor a cluster nor a model key for these. All of `pytest` does need Docker running, a browser and, the first time, the internet for helm and the language models. Without them, run the tests of the package you changed (`uv run --locked pytest packages/<name>`); CI runs the rest, and the slow checks that install the whole platform.

  For a change in `workers/sandbox`, run there: `npm ci && npm run check && npm test`.

- **Sign your commits,** so that GitHub shows them as [Verified](https://docs.github.com/en/authentication/managing-commit-signature-verification/signing-commits): `main` requires it.
- **Coding agents are fine.** You answer for every line all the same: say that you used one, and be able to explain the change yourself.
- **No real secrets,** also not in tests. Use obvious dummies (`dummy-secret-0000`).

## Parts that need more care

A change to one of these needs an issue in which the maintainer has agreed to it, and is not mixed with unrelated changes:

| Part | Why |
|---|---|
| `.github/`, `setup`, `teardown`, `deploy/` | They run with rights, in CI or on a user's machine. |
| Dependencies, lockfiles, image digests and other [pins](AGENTS.md#pins), `renovate.json`, `deny.toml` | They decide which foreign code comes in, and the diff does not show it. |
| `crates/`, `workers/sandbox/`, the PII service | A model credential or personal data passes through them. |
| Network policies, the sandbox backends | They hold an agent in its box. |
| `AGENTS.md`, `CLAUDE.md`, `.amp.toml` | Coding agents follow them. |

## What happens then

1. **CI waits for the maintainer.** Workflows of a pull request from outside start only once the maintainer has looked at the diff and approved the run. After each push that can take a while.
2. **Code scanning** looks for security holes in the code (CodeQL) and in the workflows ([zizmor](https://docs.zizmor.sh/)). It finds known patterns, not every hole, and replaces no review.
3. **The review** reads the parts above first, then asks: does the diff do only what the title says, does a test prove it, and is every line understood? What is unclear is asked, not merged.
4. **Only the maintainer merges.** A pull request that does not fit is closed with a reason.

Your contribution is licensed like the repository: Apache-2.0, see [LICENSE](LICENSE).
