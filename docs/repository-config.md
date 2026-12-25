# Repository config

`.amp.toml` at the root of a repository names the toolchains its agents need and can raise the limits of the box ([ADR-0018](adr/0018-repository-config.md), spec: [Repository config](spec/repository-runs.md#repository-config)). With it, `amp run --repository` works on the repository as it is; AMP needs to know nothing about its language.

```toml
[toolchains]
python = "3.13.18"
node = "22.24.0"

[limits]
memory_mib = { value = 8192, reason = "linking the workspace needs it" }
```

The file is optional. Without it the agent has what its image has and the box its default size, and `amp run --repository` shows an example to start from.

## Which file counts

The one in the run's start commit, and no other: a change that is not committed does not count, and neither does anything the agent writes. AMP reads it from git's objects before the box exists. An agent that changes `.amp.toml` changes nothing about its own run; the change is part of its patch, for you to review like any other.

## `[toolchains]`

`<name> = "<version>"`, one exact version each, in any combination. Each toolchain is copied into the box, and its programs come first on `PATH`.

| Name | Versions in the pinned agent-microbox v0.2.0 |
|---|---|
| `node` | `22.24.0` |
| `python` | `3.13.18` |
| `rust` | `1.97.0` |

A version that is not offered ends the run before its box starts (`toolchain_rejected`, exit 11), and the message lists the available ones. AMP never takes another version instead. The toolchains are agent-microbox's: signed, pinned by digest in its release and verified for every run. A repository chooses from them and cannot bring one of its own. New versions come with a new agent-microbox release.

Packages are not installed: the box has no internet, so a build that needs packages the repository does not contain fails until [#55](https://github.com/pmkDev/agent-microbox-platform/issues/55).

## `[limits]`

| Key | Default | Highest |
|---|---|---|
| `vcpus` | 2 | 8 |
| `memory_mib` | 4096 | 8192 |
| `disk_mib` | 5120 | 17408 |

A value above the default needs a reason, `{ value = 8192, reason = "..." }`; the reason is in the run's events. A lower one can be a plain number. The highest values are what fits into the run pod, whose size the operator sets (`microvm.memoryLimit` and `microvm.workSizeLimit` in [`values.yaml`](../deploy/charts/amp-sandbox-service/values.yaml)): the box gets 2 GiB less memory and 7 GiB less disk than the pod. AMP checks them for `.amp.toml` only, not for `[limits]` in a [`.microbox.toml`](#next-to-microboxtoml).

## What is refused

A config with a mistake ends the run before its box starts (`policy_rejected`, exit 4). `amp run --repository` finds most mistakes itself and then does not hand the repository over (exit 2).

- **An unknown key**, so that a typing error is never silently without effect.
- **`packages`**: reserved for packages that may run their install scripts online, each with a reason. No package may do so yet.
- **`checks`**: reserved for the repository's own checks, which AMP does not run yet ([#54](https://github.com/pmkDev/agent-microbox-platform/issues/54)).
- **`limits.wall_clock`**: a repository cannot set the time limit yet ([#58](https://github.com/pmkDev/agent-microbox-platform/issues/58)); every run has the platform's.
- **A version that is not exact**, such as `3.13` as a number or an empty text. `"3.13"` in quotes is a version nobody offers.
- **A limit** above the default without a reason, or above the highest value.
- A file that is a link or a directory, is larger than 64 KiB, or is not TOML in UTF-8.

`devcontainer.json` is not read; [ADR-0018](adr/0018-repository-config.md) says why.

## Next to `.microbox.toml`

A repository can also have [agent-microbox's own project policy](https://github.com/pmkDev/agent-microbox/blob/v0.2.0/docs/configuration.md#project-policy-consuming-repo-microboxtoml), which the microVM backend honours as before. `[limits]` may be in one of the two files, not in both. In `.microbox.toml` they follow agent-microbox's rules, and the highest values above do not apply: only the size of the run pod bounds them. A toolchain may be in both, in the same version.

## Lite mode

Lite mode offers no toolchains and no limits yet ([#66](https://github.com/pmkDev/agent-microbox-platform/issues/66)). It refuses a start commit with an `.amp.toml` (`policy_rejected`) rather than run without what the file asks for.
