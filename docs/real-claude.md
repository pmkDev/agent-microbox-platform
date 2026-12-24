# Real Claude on the local cluster

The mock model is the default and needs no account. This page is for switching a platform that `./setup` deployed to real Claude and back, **without a stored key**: the cluster proves its own identity to Anthropic and gets tokens that live for minutes (spec: [Real Claude](spec/repository-runs.md#real-claude), [ADR-0006](adr/0006-no-real-credential-on-developer-machine.md)).

```sh
deploy/upstream.sh            # which upstream is active, and whether it costs money
deploy/upstream.sh claude     # real Claude; needs the one-time setup below
deploy/upstream.sh mock       # back to the mock model
deploy/upstream.sh identity   # this cluster's identity, for the setup at Anthropic
```

Status: the switch, its refusals and the way back are tested without an account, in CI up to Anthropic's own refusal of made-up IDs ([what is proven](#what-is-proven)). **A run with real Claude on a local cluster has not been recorded yet**: it needs the setup below (ticket [#72](https://github.com/pmkDev/agent-microbox-platform/issues/72)).

## The one-time setup at Anthropic

You need the admin role in your Anthropic organization and a running platform (`./setup`). About ten minutes.

1. **Print the cluster's identity.**

   ```sh
   deploy/upstream.sh identity
   ```

   It prints everything the Console asks for and creates `local/claude.env` for the IDs. That folder is ignored by git, and nothing in the file is secret.

2. **A workspace with a limit.** In the [Claude Console](https://platform.claude.com) create a workspace, e.g. `amp-local`, and set its monthly spend limit to **$20**. This limit is what bounds a mistake: AMP itself has no cost ceiling locally.

3. **Issuer, service account and rule.** On [Workload identity](https://platform.claude.com/keys/workload-identity) choose **Connect workload**, then the **Kubernetes** tile, and enter:

   | Field | Value |
   |---|---|
   | Issuer name | `amp-local` |
   | Issuer URL | as printed, `https://kubernetes.default.svc.cluster.local` |
   | JWKS source | **inline**, with the printed keys (the `[...]` line) |
   | Service account | a new one, e.g. `amp-local`, member of the workspace `amp-local` |
   | Subject | `system:serviceaccount:amp:amp-key-proxy`, exactly, without a `*` |
   | Audience | `https://api.anthropic.com` |
   | Workspace | `amp-local` only |
   | Scope | `workspace:developer` |
   | Token lifetime | 900 seconds |

   Keep the single-use check of identity tokens (`check_jti`) on, as it is by default. Do not reuse the issuer or a rule of the CI workflows ([evals](evals.md#the-maintainers-one-time-setup), [CI evidence](ci-evidence.md#the-maintainers-one-time-setup)): with a rule of its own, local access can be disabled on its own.

4. **The IDs** go into `local/claude.env`: the rule (`fdrl_...`), the organization (a UUID, under Settings, Organization) and the service account (`svac_...`). The workspace (`wrkspc_...`) only if the rule covers more than one.

5. **Switch and run** the coding scenario with Claude Code (full mode):

   ```sh
   deploy/upstream.sh claude
   export KUBECONFIG=~/.local/state/amp/kubeconfig
   k3s kubectl port-forward --namespace amp svc/amp-sandbox-service 8080 &
   uv run --locked amp run coding-task --agent claude-code
   deploy/upstream.sh mock
   ```

   The same scenario cost less than one cent in [CI](ci-evidence.md#what-the-first-real-runs-showed).

`deploy/upstream.sh claude` changes nothing before it has checked the file, and names every ID that is missing. If Anthropic refuses the IDs or the identity, gives no token within three minutes or does not accept the token for the API, the mock model stays or comes back, and the command says so. Anthropic answers a refusal without a reason; the [authentication history](https://platform.claude.com/keys/workload-identity?tab=history) names it.

## A new cluster

Every new cluster signs with new keys, also after `./teardown` and `./setup`, while the issuer URL stays the same. `deploy/upstream.sh claude` compares the cluster's key ID with the one it was set up for and stops with a message if they differ. Then:

1. Run `deploy/upstream.sh identity`.
2. In the Console open the issuer `amp-local` and replace its keys with the printed ones.
3. Run `deploy/upstream.sh claude`.

The rule, the service account, the workspace and the IDs stay. Two clusters at the same time need an issuer and a rule each.

## While it is on

- **Every call costs money**: coding agents and the RAG agent use the same key proxy. `amp run` names the active upstream before it starts a run.
- `./setup` refuses to run, because it would switch real Claude off without a word. Switch back first.
- `amp run pii-round-trip` needs the mock model's echo and does not pass with Claude, but its call costs money.
- `amp kill` stops real Claude like any upstream.
- To end the access for good, disable the rule in the Console.

### If a switch is cut off

Ctrl-C during a switch goes back to the mock model, and a second one does not stop that. After a power loss or a killed helm, Helm can refuse every further switch with "another operation (install/upgrade/rollback) is in progress". Make sure that no helm runs any more, then:

```sh
KUBECONFIG=~/.local/state/amp/kubeconfig ~/.local/state/amp/tools/bin/helm rollback amp-key-proxy --namespace amp
deploy/upstream.sh mock
```

The rollback may bring real Claude back, so the second command is needed in every case. While a switch back is not complete, `deploy/upstream.sh`, `amp run` and `./setup` say that real Claude may still answer ([what that can cost](limits.md#real-claude-limits)).

## Where the token lives

`deploy/upstream.sh claude` adds a second container to the key proxy's pod, the token refresher ([`crates/token-refresher`](../crates/token-refresher/README.md)): Rust, in an image without a shell, as the key proxy is.

- The kubelet gives the refresher, and only it, an identity token of the pod's service account, valid for ten minutes and only for the audience `https://api.anthropic.com`.
- The refresher exchanges it for an Anthropic token and writes that into a volume in memory which only the pod's two containers mount. The key proxy reads it there and sends it to `https://api.anthropic.com` only.
- The token is in no Secret, ConfigMap, Helm record or log and in no file on a disk (swap aside, see [limits](limits.md#real-claude-limits)), and never passes through the script or the shell. So [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh) passes with both upstreams. Switching back replaces the pod, and the token goes with it.
- The key proxy's Secret keeps `dummy-secret-0000` throughout; with real Claude the pod does not mount it.

### Lifetimes

Anthropic accepts each identity token once, and its own token lives for the shorter of the rule's 900 seconds and twice what is left of the identity token. The kubelet replaces the identity token after about eight of its ten minutes. The refresher asks for the next Anthropic token two minutes before the old one expires; if the kubelet has no new identity token yet, it waits for it and does not present the old one again. If the refresher's container restarts, the key proxy goes on with the token it has. After the machine slept, the token may have expired: the refresher notices within seconds and asks for a new one as soon as the kubelet has a new identity token, a minute or two after waking (on WSL2 only once Windows has corrected the clock; otherwise up to 13 minutes).

## Plan credits

Whether the monthly API credits of a Max or Team plan cover federated tokens is **not known yet**. Anthropic's pages (read on 2026-12-23) say that all Claude API usage in the Console organization linked to the plan draws from the credits ([API credits](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)), and that `claude -p` is covered with an API key of that organization ([support article](https://support.claude.com/en/articles/17154008-api-credits-for-max-and-team-plans)); neither names federated tokens. To find out: note the balance under Promotional credits on the Console's Billing page, run the coding scenario, and compare. Then replace this paragraph with the result (ticket [#72](https://github.com/pmkDev/agent-microbox-platform/issues/72)).

## What is proven

| Claim | Where |
|---|---|
| The refresher exchanges the pod's identity token, never presents one twice, stays up after a refusal, notices an expired token within seconds after the machine slept, and logs no token | T1, `crates/token-refresher` against a stand-in for Anthropic |
| The token's only place is the pod's memory; only the refresher holds the identity; switching back leaves nothing | T1 on the rendered chart, `packages/amp-charts/tests/test_key_proxy_federation.py` |
| Missing setup, a new cluster, a refusal and a token the API does not accept each say what is wrong and leave the mock model | T1 with stand-ins, `packages/amp-cli/tests/test_upstream_script.py` |
| In a real cluster made-up IDs are refused by Anthropic (400, before the identity is judged) and the mock model stays. With a stand-in for Anthropic the whole way works: the kubelet's identity token is exchanged, and the token reaches the upstream through the key proxy; the leak check passes in both states; switching back removes the pod | T2, the mock path of the [CI evidence workflow](ci-evidence.md#the-mock-path) |
| Anthropic accepts a local cluster's identity, and the coding scenario runs with real Claude | **not yet**: needs the setup above ([#72](https://github.com/pmkDev/agent-microbox-platform/issues/72)) |
