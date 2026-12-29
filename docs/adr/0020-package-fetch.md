# ADR-0020: Locked packages are downloaded by AMP's own code in a pod of its own, and installed in the box

- Status: accepted (maintainer decision, 2026-12-26, for the merge of [#118](https://github.com/pmkDev/agent-microbox-platform/pull/118); ticket [#55](https://github.com/pmkDev/agent-microbox-platform/issues/55). That the fetch runs before the agent in a pod without credential, agent and model access, gets only lockfiles and manifests, runs no code of a package, keeps only files with the lockfile's hash, and may reach any public HTTPS address is the spec's; how it is built was decided with the ticket)
- Amended: 2026-12-28, packages are kept for later runs (ticket [#212](https://github.com/pmkDev/agent-microbox-platform/issues/212), below)
- Date: 2026-12-25
- Spec: [Package fetch](../spec/repository-runs.md#package-fetch); builds on [ADR-0011](0011-kvm-device-plugin-runtime-default-profiles.md), [ADR-0012](0012-microvm-run-pods-fetch-their-image.md), [ADR-0018](0018-repository-config.md), [ADR-0019](0019-checks-in-a-second-sandbox.md) and agent-microbox's INV-05 and INV-31

## Context

A box is offline, and a real project needs packages. Somebody has to download them, and that somebody reads a lockfile that a stranger may have written and receives archives that a stranger did write. Package managers are bad at both: an install runs scripts, a source build runs a build system, and files such as `.npmrc`, `pip.conf` or `.cargo/config.toml` can name other registries and programs to start.

agent-microbox v0.2.0 copies a folder of prepared packages into the box and leaves the responsibility for its content to the caller (INV-05).

## Decision

- **A repository names its lockfiles,** `lockfiles = ["uv.lock", "web/package-lock.json"]` in `.amp.toml`, read from the start commit. AMP knows `uv.lock` (Python), `package-lock.json` (Node, version 2 or 3) and `Cargo.lock` (Rust). Each has a hash for every file. The [reference](../repository-config.md#lockfiles) has the rules.
- **No package manager runs in the fetch.** AMP's own code reads the lockfiles as text, works out which files a Linux x86_64 box needs, and downloads them. It opens no archive. So there is nothing that a package or a configuration file of the repository could start, and none of those files gets there.
- **The sandbox service reads the config and the lockfiles** from the start commit, because it has to know whether there is a fetch, and because the fetch's pod gets no source. So git now takes an untrusted commit in where the service's API token is. It unpacks no file, checks every object, runs as one thread with a time limit, and may ask for at most 64 MiB in one piece; a commit that needs more is left to the run pod, and is refused there if it names lockfiles. The lockfiles have 16 MiB together. In tests made for it git took at most 125 MiB, and the service has 512 MiB for two runs at a time. The lockfiles' own format is read in the fetch's pod and the run pod only; lite mode, which has no run pod, reads it in a limited child process of the service (see the addition of 2026-12-28).
- **Only the three public registries,** `files.pythonhosted.org`, `registry.npmjs.org` and `static.crates.io`, over HTTPS, without following a redirect. A package from another registry, a git or URL source, or without a SHA-256, SHA-384 or SHA-512 hash ends the run and is named. Leaving it out would only show later as a riddle. For the same reason a `uv.lock` ends the run when it leaves open whether the box needs a package, as with extras that conflict, or when it was made for another environment.
- **A pod of its own** (`amp-package-fetch`) holds the lockfiles and nothing else of the run: no source, no task. It has no credential, no service-account token, no `/dev/kvm` and no forwarder, runs under restricted Pod Security, and is gone before the box exists. It uses the run image, so there is no new one.
- **The cluster bounds it.** A NetworkPolicy of its own allows HTTPS to public addresses, next to the namespace's DNS. Not the PII service, so no model; no service of the cluster; no private, link-local or other special address. The policy gate of the run pods runs first. The program refuses private addresses too and connects to exactly the address it has judged, but that is for the message: the policy is the limit.
- **Files are kept by their hash, and checked twice.** The fetch writes them into a directory of the hand-over storage that only this run's pods mount, named by algorithm and hash. The runner of the agent's box, and later that of the check box, reads the start commit's lockfiles again and copies out only the files they name, each checked again. So a fetch that was taken over could withhold a package and not swap one.
- **Installing happens in the box,** offline, as the agent's user, before the task and before the checks. This is the first time a package's code can run. npm's install scripts do run there; one that calls out is a denial event, and when it fails without its answer, the run ends and names the package.
- **A missing package ends the run with a reason.** The agent runs `amp-need-package <package> [<version>] "<why>"`, and the run ends as `packages_rejected` with that message. When `pip`, `npm` or `cargo` fails for a package that is not there, they say so and name this command. If the task then fails, the run names the package by itself.
- **The message leaves the box in its patch** (INV-31), as the report of a check box does. A run that ends like this keeps no other patch.

## Accepted limit: the fetch can reach any public HTTPS address

A NetworkPolicy cannot filter by host name, so the pod could connect to any public address on port 443. The registries' addresses belong to content networks, change, and are shared with other sites, so a list of them would be neither stable nor narrow.

What it is worth to an attacker: the pod holds the lockfiles, which the repository's owner handed over, and no secret. An attacker has to take over AMP's downloader first, which is Python's `http.client`, `ssl`, `json` and `tomllib` with the `packaging` library, through a lockfile or a registry's answer. He could then send the lockfiles anywhere, download anything, and put it where the hashes keep it from being used. An address of the cluster's own node counts as public when the node has one, and only for port 443.

## Trade-offs to decide on

- **AMP now has three lockfile readers of its own.** That is code to maintain: a new lockfile version or package source needs a change here, and until then the run is refused. In return nothing that executes foreign code runs outside a box.
- **Everything the lockfile names is downloaded,** every extra and dependency group for Python, development dependencies for Node, all targets for Rust. It takes longer than a chosen part would, and never lacks something the checks need. The limits are 1000 MiB, 10,000 packages and 10 minutes for one run.
- **Install scripts run in the agent's box with the agent's rights.** They can reach the model through the forwarder, as the agent can, and could change the workspace or fake a check. That is no more than an agent's own `npm test` would allow.
- **Public registries only.** A repository with a private registry cannot run yet. That needs a credential, and so a decision of its own.
- **An agent cannot add a package.** The run ends, and a person changes the lockfile. That is the ticket's rule, and it costs a second run.
- **`packaging` is a new direct dependency** of `amp-sandbox`. It decides which wheel fits and which condition of a dependency holds, as pip does with a copy of the same library. It is pure Python without dependencies and was in `uv.lock` already.

Rejected:

- **The package managers with their safe switches** (`npm ci --ignore-scripts`, `pip download --only-binary`, `cargo fetch`). Their safety would rest on every switch and every configuration file being known and staying the same with each version. `pip download` builds the metadata of source distributions, which runs their code; without them some projects cannot be fetched. The image would also have to carry every toolchain version.
- **A box for the fetch.** Only a patch may leave a box (INV-31), and a box with open egress would be a new kind of profile.
- **An HTTPS proxy that allows three host names.** It is the way to close the accepted limit: one more service with its own configuration, and the fetch would only be as narrow as that proxy. It can be added later without a change to anything here.
- **The registries' address ranges in the NetworkPolicy.** See above.
- **The fetch in the sandbox service or in the run pod.** The service can start and kill runs, and would need a way to the internet. The run pod has the way to the model and the workspace.
- **A volume of its own for packages.** It would need the right to create volumes, or another claim beside the hand-over storage with the same rules ([ADR-0011](0011-kvm-device-plugin-runtime-default-profiles.md#amendment-2026-12-25-the-package-fetch-writes-into-its-own-directory)).
- **Finding lockfiles by itself.** A repository can hold lockfiles of examples and tests, and a run should not start to download because a file has a certain name.
- **Fetching again for the check box.** The spec asks for the same packages, and a registry could answer differently.
- **Leaving out what cannot be fetched, or ending the run with the first failed `npm install`.** The first hides the reason. The second would end runs whose agent finds another way.

## Consequences

- A run with lockfiles takes one more pod: about 10 s of start and gate, and the downloads. The next run with the same packages downloads none of them again ([amendment](#amendment-2026-12-28-packages-are-kept-for-later-runs)).
- The run's time limit begins after the fetch, which has its own; the installation in the box counts towards it. `amp stop` ends a run in either.
- The repository's own Python packages are not installed: that needs a build backend, which `uv.lock` does not name. Tests run with the packages' directories on the path ([limits](../limits.md#package-limits)).
- The run pod's work volume may grow to 26 GiB instead of 24, because packages lie there up to twice.
- A run refused in the fetch has a message and no events: no box was started. The same holds for a config that lite mode refuses.
- (Added 2026-12-28, ticket [#66](https://github.com/pmkDev/agent-microbox-platform/issues/66).) Lite mode fetches packages the same way: the same pod, storage and code. The pod has the sandbox service's image, because lite mode has no run image, and an AppArmor profile only where the machine has AppArmor. There is no run pod to read the lockfiles a second time, so the service does, in a child process with at most 256 MiB of memory and 60 seconds and nothing of the service's environment, one at a time. The service, which joins the pod's group to read its files, then sends them to the container through the Worker, and installing them there sees the dummy key and the model's address, because a container has one environment ([limits](../limits.md#lite-mode-limits)).

## Amendment 2026-12-28: packages are kept for later runs

- Status: accepted (ticket [#212](https://github.com/pmkDev/agent-microbox-platform/issues/212), split from [#63](https://github.com/pmkDev/agent-microbox-platform/issues/63); that packages are cached on the host, that only platform components write there and that boxes never see it is the [spec's](../spec/repository-runs.md#cache))

The hand-over storage gets a directory `package-cache` with one file for each package, named by its hash.

- **Only the sandbox service writes to it.** When a run has ended, the service copies what the run's fetch got into the cache, after the fetch's pod is gone. It takes a file only if the content has the hash in its name. It copies instead of linking, because the original belongs to the pods' user.
- **The fetch's pod reads it, and no other pod.** It has a third mount, read-only. A package that is there is copied from there instead of downloaded.
- **A cache entry is no more trusted than a registry.** The fetch compares every copy with the lockfile's hash, and the runner, or in lite mode the service, does so again in front of each box, as before. An entry that was changed or damaged is downloaded again, and the service replaces it after the run.
- **At most 5 GiB and 50,000 packages.** The packages that no run used for the longest time go first.
- **It never ends a run.** A missing, unreadable or full cache costs a download and a line in the service's log.

What it changes for an attacker: a fetch that was taken over can read which public packages the platform's other runs used, and could send that out. It could make the service keep files of its choice, each under its true hash, and so push others out: as many and as large ones as an honest fetch may have, which the service holds it to. It cannot put anything in the place of a package.

Rejected:

- **Letting the fetch's pod write the cache.** One that was taken over could delete or damage it for all later runs, and fill the disk.
- **Hard links instead of copies.** They cost nothing, but the pods' user would own the entries.
- **Trusting an entry because the service checked it once.** The check costs little compared with the installation, and the disk is not the service's alone.
- **Filling the cache before the run starts.** The run would wait for a copy that only later runs need.
