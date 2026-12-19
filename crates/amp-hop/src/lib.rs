//! Shared parts of AMP's Rust Messages API hops, the key proxy and the forwarder
//! ([ADR-0002](../../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)).
//!
//! - [`messages`]: the paths a hop accepts, the request headers it passes on, the response
//!   headers it drops, its own error answers and the client it forwards with.
//! - [`credential`]: a credential in a mounted file, re-read when the file changes.
//! - [`log`]: metadata-only JSON log lines.

pub mod credential;
pub mod log;
pub mod messages;
