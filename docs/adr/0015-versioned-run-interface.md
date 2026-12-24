# ADR-0015: One versioned run interface; the factory depends on AMP, never the other way round

- Status: accepted (maintainer decisions: the boundary and the direction of the dependency in the grilling sessions of 2026-12-22 and 2026-12-23, the rules for what may change within version 1 on 2026-12-24; ticket [#51](https://github.com/pmkDev/agent-microbox-platform/issues/51))
- Date: 2026-12-24
- Amended: 2026-12-24, a web page is not a caller (ticket [#78](https://github.com/pmkDev/agent-microbox-platform/issues/78), below)
- Spec: [Two layers and one interface](../spec/repository-runs.md#two-layers-and-one-interface); builds on [ADR-0001](0001-separate-repository-pinned-microbox.md)

## Context

AMP executes one run safely and records it. A later repository, `agent-microbox-factory`, decides which runs to start and judges them. Both will change often, and so will what a run is: handed-over repositories, checks, events, stopping one run and the factory state are tickets of the same spec.

The sandbox service's HTTP API was made for the `amp` command. It had no version, its refusals differed only in prose, some of them were not JSON, and nothing said which of its answers a caller may rely on.

## Decision

- **The sandbox service's HTTP interface is the boundary**, and the platform's only one. The `amp` command, the scenarios, `./setup` and the factory start and read runs through it. [docs/run-interface.md](../run-interface.md) is its contract; what is not on that page is AMP's own and may change at any time, for example the service's Python packages, the `SandboxBackend`, the run store's layout and the cluster.
- **Dependencies point one way.** The factory depends on AMP's interface. AMP's code and configuration do not know the factory: they do not name it, call it or hold state for it. What the factory needs and the interface lacks becomes a change to the interface in this repository that makes sense for any caller.
- **The version is the first segment of every path** (`/v1/runs`). All operations of the service carry it, also the upstream's name and the kill, so that a caller deals with one version. Another version, or none, is refused with `unknown_version` and the versions the service speaks. The paths without a version are gone: every caller is in this repository and moved with them.
- **What version 1 may still become.** It may grow and never take away. What that means exactly is one list, [What may change within version 1](../run-interface.md#what-may-change-within-version-1), which belongs to this decision and is not repeated here. Its two choices with the longest reach: `running` stays the only status of a run that has not ended, so that a caller can wait for the end of a run with statuses it does not know, and steps inside a run, such as a package fetch or the checks, are told in another field; and `events` and `summary` stay at `schema_version` 1. Anything that is not on the list needs version 2, which the service can serve beside version 1.
- **A refusal has a code.** Callers go by `code`, people read `error`.
- **A test holds the page and the service together.** It reads the page's tables and asks the service for every operation, field, status, output and error in them, and fails when the service has one that the page lacks. The rules for the version are prose, which no test reads.
- **Who may reach it does not change:** the local machine only, through a port-forward. No pod may, a run pod least of all, or an agent could start runs. Login and remote access need a decision of their own.
- **A web page is not a caller** ([#78](https://github.com/pmkDev/agent-microbox-platform/issues/78)). "The local machine only" means its programs: a page open in a browser there could reach the port as well. The service refuses a request that a browser marks as coming from a page, one for a host name that is not the service's, and a `POST` body that is not marked as JSON ([Who may call it](../run-interface.md#who-may-call-it)). These rules belong to version 1 from the start: they were merged before any caller outside this repository used the interface. Added later, they would refuse what version 1 accepts, and need version 2.

Rejected:
- The version in a header or a media type: easy to forget, and a request without it needs a default, which is the unversioned interface again.
- Keeping the old paths as an alias: nobody outside this repository uses them.
- An OpenAPI document as the contract: it does not say what a status means or what a caller may rely on, so the page would be needed beside it. It can be generated later without changing the interface.
- The browser's own protection alone: CORS keeps a page from reading an answer but still sends a simple request, a rebound name passes it, and Local Network Access differs between browsers and versions and is a prompt the user can accept.
- A Python client package shared with the factory: the factory would depend on AMP's code and release cycle instead of on the interface.

## Consequences

- A change to the interface shows in a pull request as a change to its page, because the test fails otherwise.
- The exporter does not go through the interface. It is a part of AMP and reads the stored runs from the sandbox service's volume, read-only ([ADR-0007](0007-drift-split-by-data-location.md)); letting it call the service would open the service to a pod. The live demo's page has an API of its own on Cloudflare ([live demo](../live-demo.md)), where there is no sandbox service.
- Scenario (c) through `amp run pii-round-trip` starts no run: it calls the PII service as a forwarder does. It uses the interface only to name the upstream.
- The list of runs is a plain array. If it ever needs pages, they come as optional query parameters.
- An agent-microbox release that raises the `schema_version` of its events needs version 2 of the interface, or AMP translates its events.
