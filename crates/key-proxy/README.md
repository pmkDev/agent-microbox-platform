# key-proxy

The only AMP component that holds the model credential ([ADR-0002](../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md), [ADR-0005](../../docs/adr/0005-rust-for-credential-path-components.md)). It accepts the Messages API, swaps the caller's authentication for its own credential, and streams the upstream's answer back unchanged.

```sh
key-proxy --config /etc/key-proxy/config.toml
```

## Behaviour

- With a kill switch configured (`[kill_switch]`), it looks at the switch's file before anything else on every call. While the file says `active`, every call, whatever its method or path, gets `503 api_error` ("the platform's kill switch is active") and nothing is forwarded. `released`, or no file at all, lets calls through; anything else, or a file it cannot read, counts as active. A change takes effect on the next call, without a restart; a Kubernetes ConfigMap volume's `..data` swap counts as a change. If the switch's directory is missing at start (a volume that is not mounted), the proxy does not start. `amp kill` pulls it, `amp kill --release` releases it ([sandbox service](../../docs/sandbox-service.md#amp)).
- Forwards only `POST /v1/messages` and, with `count_tokens = true`, `POST /v1/messages/count_tokens`, query string included (Claude Code sends `?beta=true`). Any other path gets a Messages API `404 not_found_error`; another method on those paths gets `405 invalid_request_error`. Neither is forwarded.
- Passes upstream only `content-type`, `accept`, `user-agent`, `anthropic-version` and `anthropic-beta`. Every other request header is dropped, credential headers among them (`authorization`, `x-api-key`, `proxy-authorization`, `cookie`, any vendor's own). Then it adds its credential, if it has one: without a `[credential]` table (an upstream that needs none, such as Ollama) the request reaches the upstream with no credential header at all.
- Reads the credential from `credential.file` at start, and again whenever the file changes (another inode, size, mtime or ctime). A Kubernetes Secret volume's `..data` swap counts as a change. If the file is missing, empty or malformed at start, the proxy does not start. If a later version is unusable, it keeps the last good credential and logs `credential_reload_failed`. The file holds one token of visible ASCII; surrounding whitespace is ignored.
- Passes the response through frame by frame as it arrives: status, body and headers. It drops hop-by-hop headers and `set-cookie`. Upstream errors pass through unchanged. If the upstream cannot be reached, the caller gets `502 api_error`.
- Holds the credential in `amp_secret::Secret`, which never prints and is wiped on drop, and reads it into pre-sized buffers that are wiped too. Each request's copy (the outgoing header, and what hyper and rustls write) is marked sensitive but not wiped ([limits](../../docs/limits.md#secret-limits)).

## Configuration

TOML. Every key is required, except that the whole `[credential]` table is left out for an upstream that needs no credential and the `[kill_switch]` table is optional; unknown keys are errors.

```toml
listen = "0.0.0.0:8080"

[upstream]
name = "anthropic"                    # in log lines
url = "https://api.anthropic.com"     # http or https; no path, no query, no userinfo
count_tokens = true                   # whether the upstream supports count_tokens

[credential]
file = "/run/secrets/model-credential"
header = "x-api-key"                  # x-api-key: <credential>, for an API key
# header = "authorization"            # authorization: Bearer <credential>, for a federated token
                                      # (docs/real-claude.md, docs/ci-evidence.md)

[kill_switch]                         # optional: without it the proxy has no kill switch
file = "/run/amp/kill-switch/state"   # active or released; no file: released
```

Ollama (on the host, outside the cluster) serves the Messages API without authentication and has no `count_tokens` (it answers 404). Its configuration has no `[credential]` table, and `count_tokens = false`, so the proxy answers `count_tokens` with `404 not_found_error` itself and never forwards it:

```toml
listen = "0.0.0.0:8080"

[upstream]
name = "ollama"
url = "http://10.42.0.1:11434"        # the host on k3s's pod-network bridge; no DNS lookup
count_tokens = false
```

For https, rustls checks the upstream against the system's CA certificates (the image ships them). The connection uses HTTP/1.1 and prefers post-quantum key exchange.

## Log lines

Log lines go to stderr, one JSON object per line. They never contain headers, bodies or the credential.

| `event` | Fields |
|---|---|
| `listening` | `addr`, `upstream` |
| `request` | `method`, `path`, `status`, `latency_ms` (until the body ended), `upstream`, `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `model`. A refused request has `upstream: null` and no token counts; a count or the model is `null` when the response did not report it. |
| `credential_reloaded` | none |
| `credential_reload_failed` | `reason`: `unreadable`, `empty` or `malformed` |
| `kill_switch_active`, `kill_switch_released` | none: the switch was pulled or released (`kill_switch_active` also at start, if it is pulled) |
| `kill_switch_unreadable` | `reason`: `unreadable`, `not_a_file` or `unknown_state`; calls are refused |
| `invalid_config`, `invalid_credential`, `invalid_kill_switch`, `start_failed` | `reason` |
| `stopped` | none |

Token counts and the model are read from the response as it passes. For a stream, that is `message_start` (`message.usage`, `message.model`) and `message_delta`; for JSON, the top-level `usage` and `model`, or `input_tokens` from `count_tokens`. Nothing more than the current SSE line of those events, the `usage` object or the `model` string is kept. A model name longer than 64 characters, or with an escape or a character that is not printable ASCII, is logged as `null`. The cache counts are billed apart from `input_tokens`, so a cost computed from the log needs them ([docs/ci-evidence.md](../../docs/ci-evidence.md#the-cost-ceiling)).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Stopped by SIGTERM or SIGINT |
| 1 | Could not start: the listen address is unavailable, there are no CA certificates, or signal handlers cannot be installed |
| 2 | Invalid command line, configuration, credential file, or a kill switch without its directory |

## Image

Build `Dockerfile` from the repository root: `docker build -f crates/key-proxy/Dockerfile .`. The image is based on `gcr.io/distroless/cc-debian13:nonroot` and runs as UID 65532. It has no shell or package manager and writes nothing to disk, so run it with a read-only root filesystem and mount the configuration and the credential read-only.

## Tests

- `cargo test -p key-proxy` runs the named security tests against the real binary: credentials, allowlist, rotation, the kill switch, streaming, logs, fail-closed start, and an Ollama-like upstream (no credential injected, the caller's dropped, `count_tokens` never forwarded).
- `uv run pytest crates/key-proxy` builds the binary with cargo and runs the hop conformance suite through key proxy -> mock model. The mock requires the proxy's dummy credential, and the caller presents another one.
