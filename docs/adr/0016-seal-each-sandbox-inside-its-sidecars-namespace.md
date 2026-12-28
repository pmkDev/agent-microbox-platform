# ADR-0016: In local lite mode each sandbox is sealed inside its egress sidecar's network namespace

- Status: proposed (accepted when the maintainer merges it; ticket [#29](https://github.com/pmkDev/agent-microbox-platform/issues/29))
- Date: 2026-12-24
- Spec: [Components](../spec/amp.md#components), user stories 47 and 48; builds on [ADR-0003](0003-two-sandbox-backends.md) and [ADR-0014](0014-lite-mode-worker-calls-the-pii-service.md), which left both gaps open

## Context

Under `wrangler dev`, workerd starts an egress sidecar per sandbox and runs the sandbox's container in the sidecar's network namespace. Two things there were open to the agent. Read in the source of the pinned versions: [workerd v1.20261208.1](https://github.com/cloudflare/workerd/tree/v1.20261208.1/src/workerd/server/server/container) (wrangler 4.173.1) and [`proxy-everything` 3cb1195](https://github.com/cloudflare/proxy-everything/tree/3cb11951c249ef0b2485fa00a2ab9cad2117f7b4).

1. **The sidecar's control port.** `create_sidecar` (`client.rs`) starts the sidecar with `--http-ingress-address 0.0.0.0:39001`, a constant. The server behind it (`main.go`, `handlePut`) takes `PUT /egress` from anyone; there is no authentication and no flag for any. Go opens that address for IPv6 too, so where the machine has IPv6 it also answers on `[::1]`. From inside, the connection is loopback and never leaves the namespace, so no rule on the host sees it.
2. **Other sandboxes' egress ports.** `egress::listen` binds one listener per sandbox on the bridge's gateway, at a port the system picks, and serves every connection with that sandbox's handlers, without looking at who connects. The sidecar exempts the bridge's subnet from interception, and the host firewall has to let sandboxes reach the gateway's listeners.

What makes a fix possible: the sidecar's container has `NET_ADMIN` and `iptables`, because it writes its own interception rules. The sandbox's container has neither: Docker's default capabilities do not include `NET_ADMIN`, and the agent runs as UID 10001 without any. workerd passes the sandbox's own egress port to the sidecar as an argument (`--http-egress-port`).

Rejected:
- **A sidecar image of our own** whose entry point writes the rules before the sidecar starts. The cleanest shape: no second process and no window. But `wrangler dev` runs `docker pull` for the image `MINIFLARE_CONTAINER_EGRESS_IMAGE` names and stops when that fails, so an image built on this machine does not work. It would have to be published first, which is a change to the image workflow and one more image to scan and keep current. Worth taking up if AMP publishes such an image for another reason.
- **Rules on the host for each sandbox's address.** They cannot close the first gap. For the second they need a process with root that maps each sidecar's address to its port and follows reused addresses.
- **`NET_ADMIN` for the sandbox's container,** so that its own root helper writes the rules: gives the container the agent runs in the capability that undoes them.
- **Waiting for a change in workerd or the sidecar.** Neither has an option today; an authenticated control port upstream would replace the first rule.

## Decision

- **A guard writes the rules from inside.** `deploy/lite-sidecar-guard.sh` starts `wrangler dev` and stays next to it. It follows Docker's start events and runs the sidecar's own `ip6tables-restore` and `iptables-restore` in each new sidecar (`docker exec`). When that fails or takes more than 8 seconds, it tries again until the sidecar is sealed or gone, or 60 seconds are over: Docker can refuse a command for a moment, and the sandbox still waits. In the filter tables of that namespace: TCP to 39001 over loopback is refused, over IPv6 and IPv4; towards the bridge's subnet only replies and TCP to the gateway at the sidecar's own `--http-egress-port` pass; the rest is refused.
- **The sandbox does not start unsealed.** Each table is replaced in one transaction, so a control port that refuses connections on `127.0.0.1` and `[::1]` proves all of the rules, as long as the sidecar runs. It cannot be refused merely because the sidecar is not listening yet: workerd creates the sandbox's container only after the control port has taken the egress configuration (`ensure_sidecar` in `client.rs`). If the sidecar dies while the check waits, the port is refused without rules, but the namespace's network goes with the sidecar, so the agent reaches nothing (checked by hand on 2026-12-24: `Network is unreachable`). `amp-sandbox-prepare`, which the Worker runs as root before the agent's first command, waits for exactly that and fails after 30 seconds, and with it the run's start. The order of events does not matter, and neither does why a sidecar is not sealed: the guard is dead, Docker's events are late, a rule is refused.
- **`./setup` and T2 start it the same way.** Both start `wrangler dev` through the guard. `./setup` starts the Worker again when the guard is gone.
- **The host firewall stays as it is.** It still covers this machine, private networks and the control port from outside.

## Consequences

- New trusted code: one shell script and a check in the sandbox image. No new privilege: the guard runs as the user who runs `wrangler dev`, with the Docker access that already has, not as root.
- The guard depends on what the pinned workerd does: the sidecars' names, the two arguments, the port, and `iptables` and `wget` in the sidecar image. If a new wrangler changes one of them, runs fail to start or T2 fails; no run is silently unsealed, except if workerd moved the control port, which T2 checks (`test_the_sidecars_control_port_answers_this_machine_and_no_one_else`).
- The live demo uses the same sandbox image (since #65 without the Claude Code that lite mode's has). The sidecar belongs to `wrangler dev`, so on Cloudflare nothing should answer on the sandbox's port 39001 and the check passes at once. That is not tested before a deploy; if something did answer, every run of the demo would fail to start, and the test after the deploy (`deployed_live_demo.py`) would show it.
- The user's own containers on the default bridge are not sealed and can still connect to a sandbox's egress port ([limits](../limits.md#lite-mode-limits)).
