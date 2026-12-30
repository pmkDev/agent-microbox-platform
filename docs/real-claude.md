# Real Claude on the local cluster

The mock model is the default and needs no account. This page is for switching a platform that `./setup` deployed to real Claude and back (spec: [Real Claude](spec/repository-runs.md#real-claude), [ADR-0006](adr/0006-no-real-credential-on-developer-machine.md)). There are two ways ([side by side](../README.md#which-model-answers)):

- **Without a stored key**, the recommended one: the cluster proves its own identity to Anthropic and gets tokens that live for minutes. It needs a [one-time setup](#the-one-time-setup-at-anthropic).
- **With your own API key**, the [quick and less secure one](#with-your-own-api-key): the key is stored in the cluster.

```sh
deploy/upstream.sh            # which upstream is active, and whether it costs money
deploy/upstream.sh claude     # real Claude without a stored key; needs the one-time setup below
deploy/upstream.sh claude-key # real Claude with your own API key, which it asks for
deploy/upstream.sh mock       # back to the mock model, from either
deploy/upstream.sh identity   # this cluster's identity, for the setup at Anthropic
```

Status: both switches, their refusals and the way back are tested without an account, in CI up to Anthropic's own refusal of made-up IDs and of a made-up key ([what is proven](#what-is-proven)). The way without a stored key has run with real Claude on the reference machine, WSL2, on 2026-12-25 and 26 ([record](https://github.com/pmkDev/agent-microbox-platform/issues/72#issuecomment-8086634783)), and in lite mode on 2026-12-30 ([record](https://github.com/pmkDev/agent-microbox-platform/issues/65#issuecomment-8215820119)). A run with a real API key has not been recorded yet.

## With your own API key

1. In the [Claude Console](https://platform.claude.com) create a workspace with a monthly spend limit, and [an API key](https://platform.claude.com/settings/keys) in it. The limit is what bounds a mistake: AMP itself has no cost ceiling locally. Any other API key works too. The login of a Claude subscription (`sk-ant-oat...`) does not.
2. Run `deploy/upstream.sh claude-key` and paste the key when it asks. Nothing shows while you do.
3. Run something, e.g. the coding scenario as in [step 5 below](#the-one-time-setup-at-anthropic).
4. `deploy/upstream.sh mock` switches back and removes the key from the cluster. **If you do not need the key any more, delete it in the Console**: only that ends it.

**Why it is the less secure way:** the key is valid until you delete it, and while it is switched on it is on this machine's disk, unencrypted, in the cluster's datastore. Whoever is root on the machine or administrator of the cluster can read it and use it anywhere, and switching back does not wipe the disk ([limits](limits.md#real-claude-limits)). The way without a stored key has a token that is worthless after 20 minutes.

What AMP does about the rest:

- The command reads the key from the terminal only, once and without echo. It refuses one as an argument and ignores one that is piped in or in the environment (`ANTHROPIC_API_KEY`): those have been in your shell's history, a file or the process list. Ctrl-Z does nothing while the command runs, because the shell would show what you type afterwards; get the key in another window.
- The key is in one Secret, `amp/amp-own-api-key`, which only the key proxy's pod mounts. It goes there through a pipe: it is in no argument, environment variable, file or log, and not in Helm's records. The Secret with the dummy stays as it is.
- The key proxy sends it to `https://api.anthropic.com` only. Agents, the PII service and the RAG agent never see it.
- A key that Anthropic does not accept is removed again, and the mock model comes back. Until then model calls fail.
- [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh) fails while the key is stored, on purpose, and names its Secret. If it names anything else, that is a leak.

The test call is free and says nothing about credit: a key whose workspace cannot pay is accepted, and the first run fails.

## The one-time setup at Anthropic

For the way without a stored key.

You need the admin role in your Anthropic organization, a running platform (`./setup`) and [uv](https://docs.astral.sh/uv/) for the `amp` command. About ten minutes.

1. **Print the cluster's identity.**

   ```sh
   deploy/upstream.sh identity
   ```

   It prints everything the Console asks for and creates `local/claude.env` for the IDs. That folder is ignored by git, and nothing in the file is secret.

2. **A workspace with a limit.** In the [Claude Console](https://platform.claude.com) create a workspace, e.g. `amp-local`, and set its monthly spend limit to **$20**. This limit is what bounds a mistake: AMP itself has no cost ceiling locally.

3. **Issuer, service account and rule**, in this order (the Console as of 2026-12-25):

   - **Issuer.** On [Workload identity](https://platform.claude.com/keys/workload-identity) register an issuer:

     | Field | Value |
     |---|---|
     | Name | `amp-local` |
     | Issuer | as printed, `https://kubernetes.default.svc.cluster.local` |
     | JWKS source | change it from OIDC discovery to **inline**, with the printed keys (the `[...]` line) |
     | Enforce single-use tokens | on, as it is by default |
     | Maximum token lifetime | 1 hour, as it is by default |

   - **Service account.** On [Service accounts](https://platform.claude.com/keys/service-accounts) create `amp-local`. Then choose **Add to workspace** there: `amp-local`, with the role Workspace Developer. Until then the rule cannot select that workspace. The account also stays in the workspace Default, which cannot be changed and does no harm: the rule decides.
   - **Rule.** On Workload identity create a federation rule:

     | Field | Value |
     |---|---|
     | Rule name, issuer, service account | `amp-local` |
     | Subject pattern | `system:serviceaccount:amp:amp-key-proxy`, exactly, without a `*` |
     | Expected audience | `https://api.anthropic.com` |
     | Workspaces | `amp-local` only: **remove Default**, or the $20 limit does not hold |
     | OAuth scope | `workspace:developer` |
     | Token lifetime | 1 hour. Anthropic caps it at twice what is left of the cluster's identity token, so 20 minutes at most. 10 minutes would leave no margin for [renewing it](#lifetimes) |

   Do not reuse the issuer or a rule of the CI workflows ([evals](evals.md#the-maintainers-one-time-setup), [CI evidence](ci-evidence.md#the-maintainers-one-time-setup)): with a rule of its own, local access can be disabled on its own.

4. **The IDs** go into `local/claude.env`: the rule (`fdrl_...`), the organization (a UUID, under Settings, Organization) and the service account (`svac_...`). The workspace (`wrkspc_...`) only if the rule covers more than one.

5. **Switch and run** the coding scenario with Claude Code, in full or in [lite mode](container-backend.md#claude-code):

   ```sh
   deploy/upstream.sh claude
   export KUBECONFIG=~/.local/state/amp/kubeconfig
   k3s kubectl port-forward --namespace amp svc/amp-sandbox-service 8080 &
   uv run --locked amp run coding-task --agent claude-code
   deploy/upstream.sh mock
   ```

   Without uv, the CLI image that `./setup` built does the same: `docker images localhost/amp/cli` shows its tag, then `docker run --rm --network host localhost/amp/cli:<tag> --url http://127.0.0.1:8080 run coding-task --agent claude-code`.

   The same scenario cost less than one cent here and in [CI](ci-evidence.md#what-the-first-real-runs-showed).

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
- To change from one way to the other, switch back to the mock model first.
- Before `./teardown` switch back too. It removes the Secret with your API key along with everything else, but only if the cluster answers: with a k3s that was there before `./setup` and is stopped it ends with an error, and the Secret stays until you start k3s and run it again. And it does not remind you that the key stays valid at Anthropic.
- To end the access for good, disable the rule or delete the API key in the Console.

### If a switch is cut off

Until the command says `the upstream is real Claude`, everything that ends it goes back to the mock model and removes your API key: an error, Ctrl-C, Ctrl-\, `kill`, a closed terminal, or the end of a pipe such as `2>&1 | tee log`. It takes up to a few minutes, and a second Ctrl-C does not stop it. Ctrl-Z does not stop the command either. With `| tee` it does stop `tee`: nothing shows any more until you type `fg`, while the switch goes on. Whenever its errors go into a pipe or a file, the command says how a cut-off switch ended on the terminal as well, because Ctrl-C ends `tee` too; if `tee` is still there, you see those lines twice. `deploy/upstream.sh status` tells the same at any time. A switch back (`deploy/upstream.sh mock`) that you interrupt says that it is not complete; in its first moment it only looks, and an interrupt then changes nothing and says nothing. Closing its terminal does not stop it.

After a `kill -9`, a power loss or a shut-down WSL2 nothing can go back by itself: real Claude may stay on and your key stored. Look, and switch back:

```sh
deploy/upstream.sh status
deploy/upstream.sh mock
```

After a power loss or a killed helm, Helm can also refuse every further switch with "another operation (install/upgrade/rollback) is in progress". Make sure that no helm runs any more, then:

```sh
KUBECONFIG=~/.local/state/amp/kubeconfig ~/.local/state/amp/tools/bin/helm rollback amp-key-proxy --namespace amp
deploy/upstream.sh mock
```

The rollback may bring real Claude back, so the second command is needed in every case. While a switch back is not complete, `deploy/upstream.sh`, `amp run` and `./setup` say that real Claude may still answer ([what that can cost](limits.md#real-claude-limits)).

## Where the token lives

This is about the way without a stored key; where [your own API key](#with-your-own-api-key) is, is above. `deploy/upstream.sh claude` adds a second container to the key proxy's pod, the token refresher ([`crates/token-refresher`](../crates/token-refresher/README.md)): Rust, in an image without a shell, as the key proxy is.

- The kubelet gives the refresher, and only it, an identity token of the pod's service account, valid for ten minutes and only for the audience `https://api.anthropic.com`.
- The refresher exchanges it for an Anthropic token and writes that into a volume in memory which only the pod's two containers mount. The key proxy reads it there and sends it to `https://api.anthropic.com` only.
- The token is in no Secret, ConfigMap, Helm record or log and in no file on a disk (swap aside, see [limits](limits.md#real-claude-limits)), and never passes through the script or the shell. So [`deploy/check-no-real-key.sh`](../deploy/check-no-real-key.sh) passes with the mock model and with the token. Switching back replaces the pod, and the token goes with it.
- The key proxy's Secret keeps `dummy-secret-0000` throughout; with real Claude the pod does not mount it.

### Lifetimes

Anthropic accepts each identity token once, and its own token lives for the shorter of the rule's hour and twice what is left of the identity token: 20 minutes at most. The kubelet replaces the identity token after about eight of its ten minutes. The refresher asks for the next Anthropic token two minutes before the old one expires; if the kubelet has no new identity token yet, it waits for it and does not present the old one again. If the refresher's container restarts, the key proxy goes on with the token it has. After the machine slept, the token may have expired: the refresher notices within seconds and asks for a new one as soon as the kubelet has a new identity token, a minute or two after waking (on WSL2 only once Windows has corrected the clock; otherwise up to 18 minutes).

## Plan credits

Whether the monthly API credits of a Max, Ultra or Team plan cover federated tokens is **not known**. The runs of ticket [#72](https://github.com/pmkDev/agent-microbox-platform/issues/72) could not show it: the maintainer saw no promotional credits in the Console, and its Cost page shows what the runs cost, not what paid for them. Anthropic's pages (read again on 2026-12-26) say that covered usage in the Console organization linked to the plan draws from the credits ([API credits](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)), and that the Agent SDK and `claude -p` are covered with an API key of that organization ([support article](https://support.claude.com/en/articles/17154008-api-credits-for-max-and-team-plans)); neither names federated tokens. To find out with a linked plan: compare the Promotional credits on the Console's [Billing page](https://platform.claude.com/spending/billing) before and after some runs. One run of the coding scenario costs about a third of a cent.

## What is proven

| Claim | Where |
|---|---|
| The refresher exchanges the pod's identity token, never presents one twice, stays up after a refusal, notices an expired token within seconds after the machine slept, and logs no token | T1, `crates/token-refresher` against a stand-in for Anthropic |
| The token's only place is the pod's memory; only the refresher holds the identity; switching back leaves nothing | T1 on the rendered chart, `packages/amp-charts/tests/test_key_proxy_federation.py` |
| Missing setup, a new cluster, a refusal and a token the API does not accept each say what is wrong and leave the mock model | T1 with stand-ins, `packages/amp-cli/tests/test_upstream_script.py` |
| In a real cluster made-up IDs are refused by Anthropic (400, before the identity is judged) and the mock model stays. With a stand-in for Anthropic the whole way works: the kubelet's identity token is exchanged, and the token reaches the upstream through the key proxy; the leak check passes in both states; switching back removes the pod | T2, the mock path of the [CI evidence workflow](ci-evidence.md#the-mock-path) |
| Your own key is read from a terminal without echo, and is in no argument or environment of any process, not on the terminal, in the shell's history or a file, only in its Secret; a wrong one leaves the mock model and no key. It stays unseen after the command was suspended at the prompt; Ctrl-C, Ctrl-\, `kill`, a closed terminal and the end of the output's reader leave the mock model and no key, until real Claude is announced. How a switch that was cut off after its first change ended, it says at whatever call that was, also when the way back fails or nobody reads its output any more | T1 with stand-ins, typed at a real terminal, `packages/amp-cli/tests/test_upstream_script.py` |
| Only the key proxy's pod mounts that Secret, and Helm renders no key | T1 on the rendered chart, `packages/amp-charts/tests/test_key_proxy_federation.py` |
| In a real cluster Anthropic refuses a made-up key (401), and the mock model stays. With a stand-in that accepts one dummy key, the coding scenario and the key hunt pass in microVMs, and the key is in no log, event, run output, API object, process or file; switching back removes it | T2, the mock path of the [CI evidence workflow](ci-evidence.md#the-mock-path) |
| Anthropic accepts a real API key this way, and a run with it works | **not yet**: needs a real key |
| Anthropic accepts a local cluster's identity, and the coding scenario runs with real Claude: right after the switch, after renewed tokens, and after the machine slept for almost seven hours (a new token about a minute after waking); then back to the mock model without a real key left | By hand on the reference machine, 2026-12-25 and 26 ([record](https://github.com/pmkDev/agent-microbox-platform/issues/72#issuecomment-8086634783)); no automatic test |
| The coding scenario runs with real Claude in lite mode too; meanwhile a key hunt in a container finds only the dummy, and no real key is stored in the cluster | By hand on the reference machine, 2026-12-30 ([record](https://github.com/pmkDev/agent-microbox-platform/issues/65#issuecomment-8215820119)); no automatic test |
