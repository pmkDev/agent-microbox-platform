//! Shared parts of AMP's Rust Messages API hops, the key proxy and the forwarder
//! ([ADR-0002](../../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)). The
//! key proxy's token refresher uses the client, the configuration rules and the log.
//!
//! - [`messages`]: the paths a hop accepts (and its [`Refusal`](messages::Refusal)s), the request headers it passes on, the response
//!   headers it drops, its own error answers and the client it forwards with.
//! - [`request`]: a forwarded request's log line and the response body that writes it.
//! - [`credential`]: a credential in a mounted file, re-read when the file changes.
//! - [`config`]: the configuration error, TOML loading and the base-URL rule.
//! - [`serve`]: exit codes, failing at start, and the accept loop until a signal.
//! - [`watch`]: what identifies a version of a watched file.
//! - [`log`]: metadata-only JSON log lines.

pub mod config;
pub mod credential;
pub mod log;
pub mod messages;
pub mod request;
pub mod serve;
pub mod watch;
