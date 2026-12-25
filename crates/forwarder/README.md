# forwarder

The first hop of a boxed agent's model path ([ADR-0002](../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md), [ADR-0005](../../docs/adr/0005-rust-for-credential-path-components.md)). It runs as a container next to microbox in each run's Job pod, listens on the pod's loopback, replaces whatever credential the agent sends with the run's identity, and passes the call to the PII service.

```sh
forwarder --config /etc/forwarder/config.toml --run-id run-7f3a
```

The configuration is the same for every run; the run id comes from the run's Job. In full mode the run pod runs it as a native sidecar with ConfigMap `amp-runs/amp-forwarder` as its configuration, Secret `amp-runs/amp-forwarder-tls` as its certificate and key, and a projected token for the audience `amp-pii-service` ([microVM backend](../../docs/microvm-backend.md)).

## Behaviour

- **TLS only.** The box reaches the forwarder as `host.microsandbox.internal:<port>` through agent-microbox's host-service entry (its ADR-0012). The runtime intercepts TLS on that port and verifies the forwarder's certificate for `host.microsandbox.internal` against a CA scoped to that upstream. So the forwarder serves TLS 1.2 or 1.3 with the configured certificate, offers HTTP/1.1 only (ALPN `http/1.1`, or none), and does not answer plain HTTP. A handshake that fails or takes longer than 10 s ends that connection and logs `tls_handshake_failed`.
- **Loopback only.** `listen` must be a loopback address; anything else is an invalid configuration.
- Forwards only `POST /v1/messages` and `POST /v1/messages/count_tokens`, query string included: the paths the key proxy accepts. Whether the upstream supports `count_tokens` is the key proxy's decision. The process recorder's two paths are answered here (next point). Any other path gets a Messages API `404 not_found_error`; another method on those paths gets `405 invalid_request_error`. Neither is forwarded.
- Passes on only `content-type`, `accept`, `user-agent`, `anthropic-version` and `anthropic-beta`. Every other request header is dropped: every credential header (`authorization`, `x-api-key`, `proxy-authorization`, `cookie`, any vendor's own), and the PII service's session headers (`x-run-id`, `x-amp-session`, `x-amp-visitor`), so the agent can neither authenticate nor name a run or session of its own. Then it adds `x-run-id: <run id>` and `authorization: Bearer <service-account token>`.
- **Takes the reports of the box's process recorder.** From agent-microbox v0.2.0 on, a box with a host service has a recorder that must register there before the agent starts; if it cannot, the run fails. `POST /process-recorder/v1/register` registers it once per forwarder process (`201` with a random key; `409` afterwards, `400` for another protocol version), so the agent, which starts later, cannot take its place. `POST /process-recorder/v1/records` takes a batch of records with that key (`204`; `401` without it, `413` above 16 MiB). The records are dropped: nothing shows them yet ([limits](../../docs/limits.md#run-log-limits)). None of this reaches the PII service.
- Reads the pod's projected service-account token from `token.file` at start, and again whenever the file changes (another inode, size, mtime or ctime). The kubelet's `..data` symlink swap counts as a change. If the file is missing, empty or malformed at start, the forwarder does not start. If a later version is unusable, it keeps the last good token and logs `credential_reload_failed`.
- Passes the PII service's response through frame by frame as it arrives: status, body and headers. It drops hop-by-hop headers and `set-cookie`, and `x-amp-pii-detections`, the PII service's count of PII values it detected in the request, which it logs instead (`pii_detections`): the microVM backend sums those lines into the run's PII counts, from which the exporter takes its PII detection rate (a drift signal). Errors pass through unchanged. If the PII service cannot be reached, the agent gets `502 api_error`.
- Holds the token in `amp_secret::Secret`, which never prints and is wiped on drop, and reads it into pre-sized buffers that are wiped too. Each request's copy (the outgoing header, and what hyper and rustls write) is marked sensitive but not wiped ([limits](../../docs/limits.md#secret-limits)).

## Configuration

TOML. Every key is required, and unknown keys are errors.

```toml
listen = "127.0.0.1:8443"                          # loopback only

[tls]
certificate = "/etc/forwarder/tls/tls.crt"         # PEM chain for host.microsandbox.internal
key = "/etc/forwarder/tls/tls.key"                 # PEM private key (PKCS#8, SEC1 or PKCS#1)

[pii_service]
url = "http://amp-pii-service.amp.svc:8080"        # http or https; no path, query or userinfo

[token]
file = "/var/run/secrets/amp/forwarder/token"      # projected, audience amp-pii-service
```

`--run-id` is 1 to 128 characters of `A-Z`, `a-z`, `0-9`, `.`, `_`, `:` and `-`, what the PII service accepts as a session id. The PII service keys its pseudonym session by caller and run id, so two runs get different pseudonyms for the same value.

For an https PII service, rustls checks it against the system's CA certificates (the image ships them).

## Log lines

Log lines go to stderr, one JSON object per line. They never contain headers, bodies, the token or the agent's credential.

| `event` | Fields |
|---|---|
| `listening` | `addr`, `run_id` |
| `request` | `method`, `path`, `status`, `latency_ms` (until the body ended), `upstream` (`pii-service`, or `null` for a refused request), `run_id`; `pii_detections` when the PII service said how many PII values it detected in the request (a count, never a value) |
| `process_recorder_registered` | `run_id` |
| `process_recorder_refused` | `path`, `status`, `run_id`. An accepted batch has no line |
| `tls_established` | `alpn`: the protocol the TLS handshake negotiated, `http/1.1`, or `null` when the client offered none |
| `tls_handshake_failed` | none |
| `credential_reloaded` | none: the token file changed |
| `credential_reload_failed` | `reason`: `unreadable`, `empty` or `malformed` |
| `invalid_config` | `reason`: the configuration file, the command line or the run id |
| `invalid_token` | `reason`: `unreadable`, `empty` or `malformed` |
| `invalid_tls` | `reason`: `certificate_unreadable`, `no_certificate`, `key_unreadable` or `key_rejected` |
| `start_failed` | `reason` |
| `stopped` | none |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Stopped by SIGTERM or SIGINT |
| 1 | Could not start: the listen address is unavailable, there are no CA certificates, or signal handlers cannot be installed |
| 2 | Invalid command line, configuration, run id, token file, certificate or key |

## Image

Build `Dockerfile` from the repository root: `docker build -f crates/forwarder/Dockerfile .`. The image is based on `gcr.io/distroless/cc-debian13:nonroot` and runs as UID 65532. It has no shell or package manager and writes nothing to disk, so run it with a read-only root filesystem and mount the configuration, the certificate and key, and the token read-only. The Job adds `--run-id <id>` to the entrypoint's arguments.

## Tests

- `cargo test -p forwarder` runs the named security tests against the real binary, over TLS with a test CA made by the `openssl` command line tool: the agent's credential never passes, every call carries the run id and the current service-account token (rotation included), unknown paths are refused, streaming is not buffered, only the first registration gets the process recorder's key and no records are taken without it, TLS only for the host-service name, ALPN picks HTTP/1.1 also for a client that prefers h2 (an h2-only client gets no connection) and each handshake logs its protocol, no token in any log, and fail-closed start. The microVM backend's T2 checks the same `tls_established` lines of a real run pod: the runtime's connection negotiates HTTP/1.1 ([microVM backend](../../docs/microvm-backend.md#what-the-tests-prove)).
- `uv run pytest crates/forwarder` builds the forwarder and the key proxy with cargo and runs the hop conformance suite, streaming included, through forwarder -> PII service -> key proxy -> mock model, with the PII service streaming and buffering. The PII service runs in process with the deployed detector and a static verifier for the forwarder's dummy token. It also proves that the PII service attributes the pseudonym session to the run id.
