# token-refresher

How a local cluster uses real Claude without a stored key ([guide](../../docs/real-claude.md), [ADR-0006](../../docs/adr/0006-no-real-credential-on-developer-machine.md#amendment-2026-12-23-real-claude-on-the-local-cluster-without-a-stored-key)). A sidecar of the [key proxy](../key-proxy/README.md): it exchanges the pod's identity token for a short-lived Anthropic token and puts that into a file in a volume in memory which only the two containers mount.

```sh
token-refresher --config /etc/token-refresher/config.toml
token-refresher --config /etc/token-refresher/config.toml --check   # exits 0 when the file holds a token
```

`deploy/upstream.sh claude` adds it to the key proxy's pod; by default it does not run.

## Behaviour

- Sends the identity token to `POST <url>/v1/oauth/token` (the RFC 7523 grant, as [Anthropic documents it](https://platform.claude.com/docs/en/manage-claude/wif-providers/kubernetes)) and nowhere else: it follows no redirect.
- Writes the token into a new file with mode 0600 and renames it over the old one, so the key proxy never reads half a token.
- Exchanges again 120 seconds before the token expires, or at half its lifetime when that is shorter. It compares the wall clock at least every five seconds, because a sleeping machine stops the clock that waits are measured with. After waking it notices within seconds and exchanges as soon as the kubelet has replaced the used identity token, usually a minute or two. That needs a wall clock that is right after waking; on WSL2 Windows has to correct it.
- Never presents an identity token again that Anthropic has judged, because Anthropic accepts each one once: it waits until the kubelet has replaced it. After no answer, 429 or 5xx it presents the same one again.
- Never exits because an exchange failed, not even the first: started again, it would present the same identity token. The key proxy goes on with the token it has.
- Holds both tokens in `amp_secret::Secret` and reads and writes them through pre-sized buffers that are wiped. hyper's and rustls's own buffers are not ([limits](../../docs/limits.md#secret-limits)).

## Configuration

TOML; unknown keys are errors. It holds paths and IDs, no secret.

```toml
identity_token_file = "/var/run/secrets/anthropic.com/token"
credential_file = "/run/secrets/model-credential/credential"

[exchange]
url = "https://api.anthropic.com"     # http or https; no path, no query, no userinfo
federation_rule_id = "fdrl_..."
organization_id = "00000000-0000-0000-0000-000000000000"
service_account_id = "svac_..."       # optional
workspace_id = "wrkspc_..."           # optional: when the rule covers more than one workspace
```

## Log lines

One JSON object per line on stderr. They never contain a token or anything of an answer but its status and error type. A failure that repeats is logged once.

| `event` | Fields |
|---|---|
| `token_refreshed` | `expires_in` (seconds) |
| `refresh_failed` | `step`: `identity_token`, `exchange` or `credential`; `status`: the HTTP status or `null`; `error`: Anthropic's error type, `unreachable`, `timeout`, `unusable_answer`, ..., or `null` |
| `waiting_for_identity_token` | none: Anthropic has judged the one that is there |
| `invalid_config`, `start_failed` | `reason` |
| `stopped` | none |

`deploy/upstream.sh` reads `refresh_failed`. The lines in `tests/fixtures/` are what both sides are tested with.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Stopped by SIGTERM or SIGINT; with `--check`: there is a token |
| 1 | Could not start: no CA certificates, or signal handlers cannot be installed; with `--check`: there is no token |
| 2 | Invalid command line or configuration |

## Image and tests

`docker build -f crates/token-refresher/Dockerfile .` from the repository root: distroless, UID 65532, no shell. `cargo test -p token-refresher` runs the real binary against a stand-in for Anthropic's token endpoint.
