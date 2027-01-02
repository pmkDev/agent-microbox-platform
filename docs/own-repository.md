# AMP on AMP

AMP's own repository has a [repository config](repository-config.md), [`.amp.toml`](../.amp.toml), so that it can be handed to AMP like any other. It names the four lockfiles, Python 3.13.18, Rust 1.100.1 and Node 22.24.0, the checks, and a disk of 10 GiB instead of 5: toolchains, packages and a debug build of the Rust workspace take almost 5 GiB.

It is tested in full mode only. [Lite mode](repository-config.md#lite-mode) honours the same file, but nobody has run AMP's own checks there.

## The checks

They run without a model, a network or Docker: `python-lint`, `python-types`, `worker`, `rust-format`, `rust-lint`, `rust-tests` and `python-tests`, in this order, so that the quick ones report even if the time runs out. A box does not install the repository's own Python packages, so the Python commands put `packages/*/src` on `PYTHONPATH`. It has no `.git` either, so `python-tests` makes one for the tests that ask git which files there are. And it has few programs: `microbox-base` is a slim Debian with `ca-certificates`, `curl` and `git`, so there is no `pgrep`, `ps`, `make` or `kill`, except for the shell's own `kill`.

`python-tests` runs the tests in six processes (`pytest-xdist`, `--dist=load`) on the box's two CPUs: most of their time they wait for another process or for a limit to pass, and one after the other they took about 90 % of the checks' time. So a test must not count on running alone, or on another test of its file having run before it in the same process. CI's `T1 tests` run them one after the other. In a real microVM on a CI runner they took 227 s on 2026-12-30 ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/52858496175/job/163633841524)).

## What the checks leave out

**A patch in a part that is left out is not proven by the checks.** CI runs everything on the pull request.

| Left out | Because | How |
|---|---|---|
| Tests with the spaCy models: most of the PII service's and the RAG agent's, the RAG evals, the `pii-round-trip` scenario and the forwarder's conformance suite | No lockfile names the models; they are downloaded from GitHub | `--leave-out=detector` |
| Tests that render the Helm charts | The pinned helm is downloaded from get.helm.sh | `--leave-out=helm`, `--leave-out=clickhouse` |
| Tests with a real Postgres or Redis | Docker | `--leave-out=pgvector`, `--leave-out=deployed`, two `--deselect` |
| The web pages' tests and the evidence shots' | A browser | `--ignore` |
| The drift rules' tests | promtool in Docker | `--ignore` |
| One test of `./setup` | It expects the `sudo` command | `--deselect` |
| One test of lite mode's Worker | It calls `pgrep`, which `microbox-base` does not have | `--deselect` |
| Two tests of the PII server's start | They start it with the models | `--deselect` |
| `amp eval pii` and `amp eval rag` | The models | Not a check |
| shellcheck | No toolchain has it | Not a check |
| `cargo deny`, `pip-audit` | Their advisory databases are online | Not a check |
| zizmor | A part of its checks is online; CI runs all of it | Not a check |
| CodeQL | It is not in the box, and its findings go to GitHub | Not a check |
| Everything that needs KVM or a cluster | A box has neither | Not a check |

`--leave-out=NAME` is this repository's own pytest option ([`conftest.py`](../conftest.py)): it leaves out every test that uses the fixture `NAME` or has `NAME` as a parameter, so a fixture that needs nothing of the kind must not share one of these names. A new test that uses one of these fixtures is left out without a change to `.amp.toml`. A new test that needs a network, Docker or a program that the box does not have fails there, and then belongs in this list. [A test](../packages/amp-sandbox/tests/test_own_repository_config.py) fails when a lockfile is not named, a toolchain differs from what the repository builds with, or a left-out path is gone.

The toolchains are agent-microbox's: a version works only if the pinned release has it. Raising Rust in `rust-toolchain.toml`, or Python's minor version in `.python-version`, fails that test until `.amp.toml` is raised too; Renovate does not do that. The test does not know which versions agent-microbox has, and does not compare Python's patch version with the Dockerfiles'. A run with a version that agent-microbox does not have [ends before its box starts](run-interface.md#statuses).

## What has been tried, and what has not

Tried on 2026-12-26 on a machine without KVM: the check box's own script ran all seven checks in a container without a network, limited to 2 CPUs and 4 GiB, with the packages prepared and installed by AMP's own code. All passed: 2078 Python tests, with 362 left out, the Rust workspace and the Worker's 89 tests. They took 841 of the 1620 seconds that a run with the default time limit leaves its checks. The samples taken during the run showed at most 5.0 GiB written and 0.7 GiB of memory in use, page cache not counted.

The run of [#64](https://github.com/pmkDev/agent-microbox-platform/issues/64) then showed most of the rest on a real machine. In CI, the T2 test that hands this repository over runs the checks in real microVMs with the published image and toolchains; they passed there on 2026-12-26 ([run](https://github.com/pmkDev/agent-microbox-platform/actions/runs/51950308492), whose T2 job failed only in that test's own count of files).

## What the proof run showed

One run under WSL2, on the maintainer's machine, not in CI, on 2026-12-26, with AMP at commit `3119a86` and `claude-sonnet-5-5`: real Claude got the ticket [#128](https://github.com/pmkDev/agent-microbox-platform/issues/128) and returned a patch that passed all seven checks. The patch is the first commit of [PR #129](https://github.com/pmkDev/agent-microbox-platform/pull/129); after a review and two more commits the maintainer merged it. The files are in [docs/evidence/own-repository/](evidence/own-repository/README.md).

- **The agent's box:** 7 min 48 s, of which Claude Code ran for 6 min 10 s and made 13 model calls. Most of the rest went into checking and copying the three toolchains and the packages (299 files, 209 MiB).
- **The checks:** 12 min 43 s in total, almost all of it Python's tests.

  | Check | Seconds |
  |---|---|
  | `python-lint` | 0.1 |
  | `python-types` | 11.0 |
  | `worker` (89 tests) | 2.6 |
  | `rust-format` | 0.1 |
  | `rust-lint` | 18.6 |
  | `rust-tests` (88 tests) | 71.1 |
  | `python-tests` (2172 tests, 364 left out) | 659.5 |

- **The cost:** Claude Code's own budget counter stood at $0.24 of its $2 before the last answer. The counter is Claude Code's estimate, not a bill, and that answer is not in it.
- **The box's walls:** the events record two denials, both DNS: `github.com` while the agent ran a test that needs a download, `pypi.org` while it ran pyright.

Still not proven:

- **That it works again.** This is one run of one small ticket. Three terminal tests of `packages/amp-cli/tests/test_upstream_script.py` (two interrupts and a closed terminal) depend on time and have failed once on a busy machine; they passed here.
- **What the PII service does to source code.** The agent's model calls went through it, so it may have replaced names in code with pseudonyms on the way to the model. The files cannot show whether it did: the log holds what the agent saw, not what the model saw. They show only that no pseudonym was left in the patch or the log, and that the agent's edits fitted the files.

## What did not work

Before the run, found while the way to it was built, tested and reviewed:

- **The agent could not read the image's own settings**, so without a permission mode on the command line Claude Code denied itself every edit and still ended with 0 ([agent-microbox#65](https://github.com/pmkDev/agent-microbox/issues/65), fixed since, in agent-microbox v0.3.0). The command below passes the mode.
- **`./setup` stayed stuck after helm was killed in the middle of an upgrade** ([#126](https://github.com/pmkDev/agent-microbox-platform/issues/126), fixed since: it names the command that frees the release).
- **A lost state directory put the time for keeping outputs back to 90 days** ([#127](https://github.com/pmkDev/agent-microbox-platform/issues/127), fixed since: `./setup` stops instead).

In the run:

- **The log does not say which tool call started which program.** All programs and their parents are in it, but 16501 of the 17030 starts are marked `clocks_differ`, and none is assigned to a tool call: the box's clock was at times at least 0.55 s ahead of the platform's, because the machine's own clock kept jumping ([limits](limits.md#run-log-limits), [#141](https://github.com/pmkDev/agent-microbox-platform/issues/141), explained since: [how to turn that off](setup.md#a-clock-that-jumps-in-wsl2)).
- **Some tests fail in the agent's box, whatever it changes.** The agent ran all of `packages/amp-cli`, with 4 failures and 4 errors. The errors are in `test_scenarios.py`, which needs a download. Three of the failures are `test_setup_goes_on_with_another_upstream_an_older_platform_or_none`, because the box has no `sudo`. The checks leave these tests out, the agent did not.
- **The agent's report is not quite right.** It says that all eight were in `test_scenarios.py`. The fourth failure was one of its own new tests, which it then fixed.

After the run, all seven checks had passed, and yet the two reviews of [PR #129](https://github.com/pmkDev/agent-microbox-platform/pull/129) found three things that had to be fixed:

- **A T2 test no longer reached what it proves.** It started its run with the command that now refuses first. It needs a cluster and KVM, so neither the agent nor the checks could run it. The review found it by reading and by trying the call against a stub; CI had not got to that test.
- **`docs/repository-config.md` contradicted itself**: a new paragraph said that the command checks the file, an old sentence that it does not.
- **No test proved "before the hand-over"**, the point of the ticket. With the check moved behind the hand-over, all 60 tests still passed.

## The proof run

How the run above was made, and how to repeat it, on a machine with [full mode](setup.md) and the [one-time setup for real Claude](real-claude.md#the-one-time-setup-at-anthropic).

1. **Pick the ticket.** #128 is solved on `main`; to give it to an agent again, add `--base 3119a86` to `amp run` in step 5 (not tried). The model does not answer the same way twice, so expect another patch. A new ticket should be done in one run, lie in code that the checks cover, and touch no credential path and no `.github/workflows/`.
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
          + " --model claude-sonnet-5-5 --permission-mode bypassPermissions --max-turns 60 --max-budget-usd 2 < /dev/null")' \
     < local/task.md)
   run_id=$(uv run --locked amp run --repository . --agent claude-code --time-limit 60 \
     --no-wait --task "$task" | python3 -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')
   uv run --locked amp follow "$run_id"
   ```

   Once the run has ended, and not before, because the run loses real Claude with it:

   ```sh
   deploy/upstream.sh mock
   ```

   - **The model.** Without `--model` the agent definition's default does the work, Claude Haiku 5.5. The budget needs a model whose price Claude Code knows: the pinned image's version, 2.1.358, has a price for Sonnet 5.5 built in (tried against a stand-in for the model API). A model it does not know it counts at another model's price, so the budget could stop too early or too late (seen with version 2.1.331 and Sonnet 5.6, [#159](https://github.com/pmkDev/agent-microbox-platform/issues/159)).
   - **The permission mode.** `bypassPermissions` lets Claude Code edit and run commands without asking: the box is the boundary, not the agent's own prompts ([agent-microbox's ADR-0001](https://github.com/pmkDev/agent-microbox/blob/v0.4.0/docs/adr/0001-the-box-is-the-boundary.md)), and agent-microbox's own runs pass the same mode. [Scenario (d)](ci-evidence.md#a-run) has the narrower `acceptEdits`, which still denies commands: its fixed task needs none, while this one has to run tests. The image's own settings ask for `bypassPermissions` too, and since agent-microbox v0.3.0 the agent can read them; the command names the mode all the same, so that it does not depend on the image.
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

   **The files of a repeat stay on your machine.** Evidence from the maintainer's machine instead of CI is allowed for the run of #64 only, and under conditions ([ADR-0006](adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-26-the-evidence-of-one-run-from-the-maintainers-machine)).
7. **Make the pull request.** `amp branch` puts the patch on a new branch; its commit is unsigned, so sign it:

   ```sh
   uv run --locked amp branch "$run_id"
   git switch "amp/$run_id"
   git commit --amend --no-edit -S
   git push -u origin HEAD
   ```

   Open the pull request and review it like any other: an agent wrote it, and [a passing check is not proof](limits.md#patch-branch-limits).
