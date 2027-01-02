# Repository config

`.amp.toml` at the root of a repository names the toolchains and the locked packages its agents need, the checks that an agent's patch has to pass, and can raise the limits of the box ([ADR-0018](adr/0018-repository-config.md), spec: [Repository config](spec/repository-runs.md#repository-config)). With it, `amp run --repository` works on the repository as it is; AMP needs to know nothing about its language.

```toml
lockfiles = ["uv.lock", "web/package-lock.json"]

[toolchains]
python = "3.13.18"
node = "22.24.0"

[checks]
tests = "python3 -m unittest"

[limits]
memory_mib = { value = 8192, reason = "linking the workspace needs it" }
```

AMP has one of its own ([AMP on AMP](own-repository.md)).

The file is optional. Without it the agent has what its image has and the box its default size, nothing checks the patch, and `amp run --repository` shows an example to start from.

## Which file counts

The one in the run's start commit, and no other: a change that is not committed does not count, and neither does anything the agent writes. AMP reads it from git's objects before the box exists. An agent that changes `.amp.toml` changes nothing about its own run; the change is part of its patch, for you to review like any other.

## `[toolchains]`

`<name> = "<version>"`, one exact version each, in any combination. Each toolchain is copied into the box, and its programs come first on `PATH`.

| Name | Versions in the pinned agent-microbox v0.4.0 |
|---|---|
| `node` | `22.24.0` |
| `python` | `3.13.18` |
| `rust` | `1.97.0`, `1.100.1` |

A version that is not offered ends the run before its box starts (`toolchain_rejected`, exit 11), and the message lists the available ones. AMP never takes another version instead. The toolchains are agent-microbox's: signed, pinned by digest in its release and verified for every run. A repository chooses from them and cannot bring one of its own. New versions come with a new agent-microbox release.

## `lockfiles`

The box has no internet. The packages that these files name are downloaded before the box exists, and installed in it before the agent starts, and again in the check box ([ADR-0020](adr/0020-package-fetch.md)). `lockfiles` is a list of at most 16 paths from the root of the repository. In TOML it has to stand before the first `[table]`.

| File | Toolchain it needs | What the agent and the checks find |
|---|---|---|
| `uv.lock` (at most one) | `python` | a virtual environment, first on `PATH`, with every package of every extra and dependency group |
| `package-lock.json`, version 2 or 3 | `node` | `node_modules` next to it, as `npm ci` makes it, install scripts included |
| `Cargo.lock` | `rust` | every crate as an offline source: `cargo build`, `cargo test` and `cargo metadata` work as usual |

- **Only the start commit's lockfiles count,** and each file must have the hash that its lockfile names. One that has another hash ends the run (`packages_rejected`, exit 12), and the message names the package.
- **Only the public registries** PyPI, npm and crates.io. A package from another registry, from git or a URL, or without a SHA-256, SHA-384 or SHA-512 hash ends the run too. A package from a path in the repository is fine: it is in the box anyway.
- **No package's code runs before the box.** An install script or a source build runs in it, offline. One that needs the internet fails there, its call is a denial event, and the run ends and names the package.
- **At most** 1000 MiB, 10,000 packages and 10 minutes of download for one run. The download is no part of the run's time limit. The installation is: it may take up to 15 minutes of the agent's time, and in the check box up to all of the checks'. The lockfiles have at most 16 MiB together.
- **Ignore `node_modules/` and `target/` in `.gitignore`.** What git does not ignore becomes part of the patch, which is then too large.

When the agent needs a package that no lockfile names, it cannot install it. It can do without it, or end the run with `amp-need-package <package> [<version>] "<why>"`, which `pip`, `npm` and `cargo` tell it when they fail for a missing package. The run is then `packages_rejected`, and its message has the package, the version if known, and the reason. A task that fails after such an attempt ends the same way. You decide, change the lockfile, and start again.

What this does not do is in the [limits](limits.md#package-limits).

## `[checks]`

`<name> = "<command>"`: when the agent has succeeded with a patch, the platform runs these commands on it, in the order of the file, and a command passes when it exits with 0 ([ADR-0019](adr/0019-checks-in-a-second-sandbox.md)). Each runs with `/bin/sh -c` at the root of the repository. A name has at most 64 characters of `a-z`, `0-9`, `-` and `_`, and starts with a letter or digit; a command has at most 4,096 bytes; there are at most 20 checks.

- **In a fresh box.** The agent's box is gone. The second one has the start commit with the patch, the same toolchains and packages and the same size. When the packages cannot be installed there, for instance because the patch changed `package.json` and not its lockfile, every check is an `error` that says so.
- **Without model and network.** A check reaches no model and no host, and has no key, whatever the agent could reach. A repository cannot change that, for its checks or for its agent ([below](#next-to-microboxtoml)).
- **The start commit's commands.** An agent that changes `[checks]` changes nothing about its own run. It can still change the tests that a command runs, and code under test can fake its own result: read the patch.
- **One after the other, in one box.** A check sees what the one before it left in the workspace. Processes it leaves running are ended, except one that has left the check's process group (`setsid`): that one can disturb the checks after it, or turn every result into `error`.
- **With one time limit for all of them**, the run's own once more (30 minutes unless [`amp run --time-limit`](sandbox-service.md#amp) or the operator sets another), of which up to three minutes are kept for the box itself. The check that runs when the time is used up is stopped and has `timed_out`, with what it printed so far; those after it do not start.

A patch that does not pass is kept. The results are in [the run](run-interface.md#checks), and [`amp run`](sandbox-service.md#amp) prints them, with the last 100 lines of a check that did not pass, and exits with 20.

## `[limits]`

| Key | Default | Highest |
|---|---|---|
| `vcpus` | 2 | 8 |
| `memory_mib` | 4096 | 8192 |
| `disk_mib` | 5120 | 17408 |

A value above the default needs a reason, `{ value = 8192, reason = "..." }`; the reason is in the run's events. A lower one can be a plain number. The highest values are what fits into the run pod, whose size the operator sets (`microvm.memoryLimit` and `microvm.workSizeLimit` in [`values.yaml`](../deploy/charts/amp-sandbox-service/values.yaml)): the box gets 2 GiB less memory and 9 GiB less disk than the pod. AMP checks them for `.amp.toml` only, not for `[limits]` in a [`.microbox.toml`](#next-to-microboxtoml).

## What is refused

A config with a mistake ends the run before its box starts (`policy_rejected`, exit 4). `amp run --repository` finds most mistakes itself and then does not hand the repository over (exit 2).

- **An unknown key**, so that a typing error is never silently without effect.
- **`packages`**: reserved for packages that may run their install scripts online, each with a reason. No package may do so yet.
- **A lockfile** with another name than [listed above](#lockfiles), without its toolchain, that the start commit does not have, or a second `uv.lock`.
- **A check** with another name than [described above](#checks), without a command, or one too many.
- **`limits.wall_clock`**: a repository cannot set the time limit. Whoever starts a run does, with [`amp run --time-limit`](sandbox-service.md#amp).
- **A version that is not exact**, such as `3.13` as a number or an empty text. `"3.13"` in quotes is a version nobody offers.
- **A limit** above the default without a reason, or above the highest value.
- A file that is a link or a directory, is larger than 64 KiB, or is not TOML in UTF-8.

`devcontainer.json` is not read; [ADR-0018](adr/0018-repository-config.md) says why.

## Next to `.microbox.toml`

A repository can also have [agent-microbox's own project policy](https://github.com/pmkDev/agent-microbox/blob/v0.4.0/docs/configuration.md#project-policy-consuming-repo-microboxtoml), for use without AMP. Of that file the microVM backend takes `[limits]` and `[toolchains]`, and refuses the rest. `[limits]` may be in one of the two files, not in both. In `.microbox.toml` they follow agent-microbox's rules, and the highest values above do not apply: only the size of the run pod bounds them. A `wall_clock` there still ends the agent's box when it is shorter than the run's time limit. For a run of more than 30 minutes AMP adds a limit to that file, which it cannot do to an inline table (`limits = { ... }`): such a run is refused. A toolchain may be in both, in the same version.

A repository has no say in its own isolation, so a run whose start commit has one of these in `.microbox.toml` ends before anything of it runs (`policy_rejected`, exit 4); `amp run --repository` refuses it even before the hand-over (exit 2, below). The message names the key. It does not matter what the key holds, nor whether you handed the repository over or named it with `--workspace` ([ADR-0018](adr/0018-repository-config.md#amendment-2026-12-25-a-repository-has-no-hooks-and-opens-no-hosts)).

| Key | Why it is refused | Instead |
|---|---|---|
| `hooks` | Its commands would run in the run pod, outside the box. | [`[checks]`](#checks) for commands on the agent's patch |
| `egress` | `allow` opens hosts to the agent; `exclude` has nothing to take away. | none yet: the agent reaches the hosts of its definition's profiles |
| `profiles` | A profile can open hosts. | the agent definition's profiles, which the operator sets |
| `secrets` | It binds a value from outside the box to hosts. | none |
| any other | AMP does not know what it would do. | none |

So is a file that AMP cannot read: a link or a directory, more than 1 MiB, not UTF-8 or not TOML 1.0. agent-microbox also reads TOML 1.1, for example a line break in an inline table, and AMP does not.

`amp run --repository` applies the same rule on your machine, before it packs or sends anything. It refuses the start commit with the platform's own message (``amp: .microbox.toml: `hooks` is refused: ...``, exit 2); an uncommitted `.microbox.toml` does not count. The platform keeps its own check and does not rely on the command, which other callers do not use. The command cannot tell the platform's mode, so it refuses such a commit in [lite mode](#lite-mode) too.

## Lite mode

Lite mode honours the file as full mode does, with these differences:

- **The packages of `lockfiles` are installed with the task's environment.** An install script can see the dummy key and the model's address, which in full mode do not exist yet at that moment. And the packages are sent into the container before the run's time limit begins. The rest of [lockfiles](#lockfiles) is the same.
- **The disk is not limited.** `disk_mib` is accepted and is in the run's events with `"enforced": false`: Docker cannot bound a container's disk on every machine.
- **Without `vcpus` and `memory_mib` a container has no limit** but the machine's. When the file names one of the two, the other gets the default above. A container gets no more CPUs than the machine has; when that is fewer than the file names, the run's events say `"enforced": false`.
- **`[limits]` in a `.microbox.toml` can hold the three names above and no other,** up to the highest values there. microbox's others, such as `patch_bytes` or `idle`, are refused, because nothing in lite mode would enforce them; instead of `wall_clock` use [`amp run --time-limit`](sandbox-service.md#amp).
- **The toolchains are built into the container image.** `./setup` checks their signatures, not every run ([ADR-0021](adr/0021-lite-modes-toolchains-are-in-its-image.md)).

What containers do not protect against is in the [limits](limits.md#lite-mode-limits).
