# AMP on AMP

AMP's own repository has a [repository config](repository-config.md), [`.amp.toml`](../.amp.toml), so that it can be handed to AMP like any other. It names the four lockfiles, Python 3.13.18, Rust 1.97.0 and Node 22.24.0, the checks, and a disk of 10 GiB instead of 5: toolchains, packages and a debug build of the Rust workspace take almost 5 GiB.

It needs full mode. [Lite mode](repository-config.md#lite-mode) refuses a commit with an `.amp.toml`.

## The checks

They run without a model, a network or Docker: `python-lint`, `python-types`, `worker`, `rust-format`, `rust-lint`, `rust-tests` and `python-tests`, in this order, so that the quick ones report even if the time runs out. A box does not install the repository's own Python packages, so the Python commands put `packages/*/src` on `PYTHONPATH`. It has no `.git` either, so `python-tests` makes one for the tests that ask git which files there are. And it has few programs: `microbox-base` is a slim Debian with `ca-certificates`, `curl` and `git`, so there is no `pgrep`, `ps`, `make` or `kill`, except for the shell's own `kill`.

## What the checks leave out

**A patch in a part that is left out is not proven by the checks.** CI runs everything on the pull request.

| Left out | Because | How |
|---|---|---|
| Tests with the spaCy models: most of the PII service's and the RAG agent's, the RAG evals, the `pii-round-trip` scenario and the forwarder's conformance suite | No lockfile names the models; they are downloaded from GitHub | `--leave-out=detector` |
| Tests that render the Helm charts | The pinned helm is downloaded from get.helm.sh | `--leave-out=helm`, `--leave-out=clickhouse` |
| Tests with a real Postgres or Redis | Docker | `--leave-out=pgvector`, `--leave-out=deployed`, two `--deselect` |
| The web pages' tests | A browser | `--ignore` |
| The drift rules' tests | promtool in Docker | `--ignore` |
| One test of `./setup` | It expects the `docker` command | `--deselect` |
| One test of lite mode's Worker | It calls `pgrep`, which `microbox-base` does not have | `--deselect` |
| Two tests of the PII server's start | They start it with the models | `--deselect` |
| `amp eval pii` and `amp eval rag` | The models | Not a check |
| shellcheck | No toolchain has it | Not a check |
| `cargo deny`, `pip-audit` | Their advisory databases are online | Not a check |
| Everything that needs KVM or a cluster | A box has neither | Not a check |

`--leave-out=NAME` is this repository's own pytest option ([`conftest.py`](../conftest.py)): it leaves out every test that uses the fixture `NAME` or has `NAME` as a parameter, so a fixture that needs nothing of the kind must not share one of these names. A new test that uses one of these fixtures is left out without a change to `.amp.toml`. A new test that needs a network, Docker or a program that the box does not have fails there, and then belongs in this list. [A test](../packages/amp-sandbox/tests/test_own_repository_config.py) fails when a lockfile is not named, a toolchain differs from what the repository builds with, or a left-out path is gone.

The toolchains are agent-microbox's: a version works only if the pinned release has it. Raising Rust in `rust-toolchain.toml`, or Python's minor version in `.python-version`, fails that test until `.amp.toml` is raised too; Renovate does not do that. The test does not know which versions agent-microbox has, and does not compare Python's patch version with the Dockerfiles'. A run with a version that agent-microbox does not have [ends before its box starts](run-interface.md#statuses).

## What has been tried, and what has not

Tried on 2026-12-26 on a machine without KVM: the check box's own script ran all seven checks in a container without a network, limited to 2 CPUs and 4 GiB, with the packages prepared and installed by AMP's own code. All passed: 2078 Python tests, with 362 left out, the Rust workspace and the Worker's 89 tests. They took 841 of the 1620 seconds that a run with the default time limit leaves its checks. The samples taken during the run showed at most 5.0 GiB written and 0.7 GiB of memory in use, page cache not counted.

Not proven until the run of [#64](https://github.com/pmkDev/agent-microbox-platform/issues/64):

- **A microVM on the maintainer's machine.** In CI, the T2 test that hands this repository over runs these checks in real microVMs with the published image and toolchains; they passed there on 2026-12-26 ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/51950308492), whose T2 job failed only in that test's own count of files). With the packages and the agent's box that took 16 minutes. How fast the maintainer's machine is, is not known. Three terminal tests of `packages/amp-cli/tests/test_upstream_script.py` (two interrupts and a closed terminal) depend on time and have failed once on a busy machine; a slow box could show the same.
- **The package fetch in its pod.** AMP's code fetched the 288 packages (209 MiB), through another proxy and outside a cluster.
- **Claude Code on this repository.** Its task, its turns and its cost.
- **The PII service on source code.** The agent's model calls go through it, so it may replace names in code with pseudonyms on the way to the model. It restores them in answers; how well that works over a whole task on this repository has not been tried.

## The proof run

For [#64](https://github.com/pmkDev/agent-microbox-platform/issues/64), on a machine with [full mode](setup.md) and the [one-time setup for real Claude](real-claude.md#the-one-time-setup-at-anthropic).

1. **Pick the ticket.** It should be done in one run, lie in code that the checks cover, and touch no credential path and no `.github/workflows/`.
2. **Deploy the current `main`** from a clean checkout:

   ```sh
   git switch main && git pull
   ./setup --mode full
   export KUBECONFIG=~/.local/state/amp/kubeconfig
   k3s kubectl port-forward --namespace amp svc/amp-sandbox-service 8080 &
   ```

3. **Try the box for free.** A scripted run takes the same packages, toolchains, limits and checks, and calls no model:

   ```sh
   uv run --locked amp run --repository . --agent scripted --time-limit 60 \
     --task 'echo >> docs/own-repository.md'
   ```

   Go on only when it ends with 0: this run has a patch, so every check passed.
4. **Write the task** to `local/task.md`, which git ignores: the ticket's text, and what the agent has to know about its box:

   ```text
   You work on a copy of this repository in a box without internet and without a git
   repository. AGENTS.md applies, except for branches, commits and pull requests: leave your
   changes in the files. There is no uv: run python3, pytest, ruff, pyright, cargo, node and
   npm directly, with PYTHONPATH as in .amp.toml. Write the test first. Run the tests of what
   you change; the whole suite takes longer than one command may, and runs after you. Do not
   change .amp.toml, .microbox.toml or .github/workflows/.
   ```

   `.microbox.toml` is in the box because of the disk limit; [a patch that touches it is lost](limits.md#microvm-backend-limits).
5. **Switch to real Claude.** From here on it costs money:

   ```sh
   deploy/upstream.sh claude
   ```

   Then start the run and follow it, in one shell; the next steps use its `run_id`:

   ```sh
   task=$(python3 -c 'import shlex, sys; print("claude -p " + shlex.quote(sys.stdin.read())
          + " --permission-mode bypassPermissions --max-turns 60 --max-budget-usd 2 < /dev/null")' \
     < local/task.md)
   run_id=$(uv run --locked amp run --repository . --agent claude-code --time-limit 60 \
     --no-wait --task "$task" | python3 -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')
   uv run --locked amp follow "$run_id"
   ```

   Once the run has ended, and not before, because the run loses real Claude with it:

   ```sh
   deploy/upstream.sh mock
   ```

   - **The permission mode.** Without one, Claude Code denies itself every edit and command and still ends with 0. `bypassPermissions` lets it do both without asking: the box is the boundary, not the agent's own prompts ([agent-microbox's ADR-0001](https://github.com/pmkDev/agent-microbox/blob/v0.2.0/docs/adr/0001-the-box-is-the-boundary.md)), and agent-microbox's own runs pass the same mode. [Scenario (d)](ci-evidence.md#a-run) has the narrower `acceptEdits`, which still denies commands: its fixed task needs none, while this one has to run tests. The image's own settings ask for `bypassPermissions` too, but the agent cannot read them ([agent-microbox#65](https://github.com/pmkDev/agent-microbox/issues/65)).
   - **0 does not always mean that the checks passed.** A run that changed nothing has no patch, so no check runs, and it ends with 0 as well. The checks passed when `amp follow` also printed a line that begins `amp: check NAME: passed` for each of the seven. Without a patch it prints none, and `amp branch` says `has no patch`; the log then says what Claude Code did instead.
   - **The limits.** The budget and the turns are Claude Code's own limits, set in the box; the workspace's limit at Anthropic is the one that holds. When Claude Code stops at its turns or its budget, the run fails and has no patch; the log is kept.
6. **Keep the evidence before anything restarts the sandbox service**, which [forgets its runs](run-interface.md#operations):

   ```sh
   mkdir -p local/proof
   for output in patch checks log events summary factory_state; do
     curl -fsS "http://127.0.0.1:8080/v1/runs/$run_id/outputs/$output" -o "local/proof/$output"
   done
   uv run --locked python -m amp_eval.evidence leak-check local/proof
   ```

   The last command names every file with something shaped like an Anthropic key. **It does not replace reading:** read the files for credentials and personal data before any of them is committed. The log holds what the agent and the model told each other, file contents included.

   This evidence comes from the maintainer's machine, not from CI. [ADR-0006](adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-26-the-evidence-of-one-run-from-the-maintainers-machine) allows that for this one run and says under which conditions: among them, the evidence says where it was made.
7. **Make the pull request.** `amp branch` puts the patch on a new branch; its commit is unsigned, so sign it:

   ```sh
   uv run --locked amp branch "$run_id"
   git switch "amp/$run_id"
   git commit --amend --no-edit -S
   git push -u origin HEAD
   ```

   Open the pull request and review it like any other: an agent wrote it, and [a passing check is not proof](limits.md#patch-branch-limits).
