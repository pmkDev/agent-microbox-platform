# ADR-0018: A repository names its toolchains in `.amp.toml`, read from the start commit; `devcontainer.json` is not read

- Status: accepted (maintainer decision, 2026-12-25, with the merge of [#104](https://github.com/pmkDev/agent-microbox-platform/pull/104); what the file is for, that it is read from the start commit, and that `devcontainer.json` is not are the spec's; the file's name and format, and how its limits reach agent-microbox, were decided with ticket [#53](https://github.com/pmkDev/agent-microbox-platform/issues/53))
- Date: 2026-12-25
- Spec: [Repository config](../spec/repository-runs.md#repository-config), [Toolchain bundles](../spec/repository-runs.md#toolchain-bundles-agent-microbox); builds on [ADR-0001](0001-separate-repository-pinned-microbox.md) and agent-microbox's [ADR-0013](https://github.com/pmkDev/agent-microbox/blob/v0.2.0/docs/adr/0013-toolchain-bundles.md)

## Context

An agent can only build and test a repository with the repository's own language at the version it uses. AMP should not have to know every language, and a repository must not get a say in its own isolation: it is untrusted input, and an agent writes into it.

agent-microbox v0.2.0 has signed toolchain bundles, pinned by digest in its release, which it copies into the box. Its command line takes a toolchain by name and version. It takes limits only from a profile or from the project policy, `.microbox.toml`, of the commit it starts from.

## Decision

- **One small file, `.amp.toml`,** at the root of the repository, with `[toolchains]` (name and exact version) and `[limits]` (CPU, memory, disk). The [reference](../repository-config.md) has the details.
- **It is read from the start commit's git objects,** never from a working tree, before the box exists. So an agent cannot change its own run, and two runs on one commit have the same config.
- **It chooses, it does not bring.** The config names a version; the image, registry and digest are agent-microbox's. A version that is not offered ends the run. AMP keeps no list of its own that could disagree.
- **Every key does something now, or is an error.** Unknown keys are refused. `packages` and `limits.wall_clock` are reserved (`checks` was too, until [ADR-0019](0019-checks-in-a-second-sandbox.md)): refused too, with what they will be for. They can be added later without a new format, and until then nobody believes that something is in force which is not.
- **A limit above the default needs a reason,** which is in the run's events, and has a ceiling: what fits into the run pod. The ceiling covers `.amp.toml` only; AMP does not check `[limits]` that a repository sets in `.microbox.toml` instead, which only the size of the run pod bounds.
- **Limits reach agent-microbox through a derived commit.** The runner takes the start commit, adds `[limits]` to its `.microbox.toml`, and gives microbox the result as the base commit. It exists only in the run pod. The events name the start commit, with the derived one as `microbox_commit`, and a patch counts only when it applies to the start commit.
- **A backend that cannot honour a config refuses it.** Lite mode does so for now.

### Why `devcontainer.json` is not read

Many repositories have one, and it names a toolchain. But it is made to describe a developer's own container, and what it can ask for contradicts ADR-0001's rule that agent-microbox's pinned release decides what a box is:

- it names an image or a Dockerfile, so a repository would bring its own box;
- it mounts host folders and asks for privileges and capabilities;
- it runs commands on the host (`initializeCommand`) and when the container starts;
- its features are scripts from a registry that run as root during the build.

Reading only the harmless part would be worse than reading none of it: the same file would mean one thing in an editor and another in AMP, and a repository would run with parts of its description silently left out.

Rejected:
- **`.microbox.toml` as the one file.** It has toolchains and limits already. But it also holds hooks, egress and secrets, which are agent-microbox's subject and not AMP's, it has no place for checks and packages, and the container backend does not know it.
- **`.tool-versions`, `rust-toolchain.toml`, `.nvmrc`, `.python-version`.** They often hold ranges or channels, each in a format of its own, and none has a place for limits and checks.
- **The config as part of the request.** Then the caller would decide, and the same commit could run in two ways without a trace in the repository.
- **Limits as a key of the agent definition.** They depend on the repository, not on the agent.

## Consequences

- A repository with a config that AMP cannot honour does not run at all. That is meant: the message names the key.
- The derived commit shows in the box: an agent finds an `.microbox.toml` with AMP's lines there when its repository raises limits. A patch that changes AMP's lines or the ones next to them, or creates or deletes the file, does not apply to the start commit and is refused as a whole. A change further up in a longer `.microbox.toml` applies and is kept, to be reviewed like the rest of the patch. An option for limits on microbox's command line would make the derived commit unnecessary.
- A new toolchain version needs an agent-microbox release and a raised pin in AMP.
- Two files can now say something about a run. `[limits]` in both is an error, so it is never unclear which one holds.
