//! AMP's forwarder: next to microbox in a run's pod
//! ([ADR-0002](../../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)).
//!
//! `forwarder --config <file> --run-id <id>` listens on loopback for the Messages API over
//! TLS, as the box reaches it through agent-microbox's host-service entry. It drops every
//! credential the agent sends, adds `X-Run-Id` and the pod's projected service-account
//! token, forwards to the PII service, and streams the answer back unchanged. See the
//! crate's README for configuration, log lines and exit codes.

mod config;
mod forward;
mod tls;

use std::ffi::OsString;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use amp_hop::credential::{CredentialFile, CredentialHeader};
use amp_hop::log;
use hyper::header::HeaderValue;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper_util::rt::TokioIo;
use tokio::net::TcpListener;
use tokio::signal::unix::{SignalKind, signal};
use tokio_rustls::TlsAcceptor;

use crate::config::Config;
use crate::forward::Forwarder;

/// Stopped by SIGTERM or SIGINT.
const EXIT_STOPPED: u8 = 0;
/// Could not start: listen address unavailable, no TLS roots, signal handlers.
const EXIT_START_FAILED: u8 = 1;
/// Invalid command line, configuration, run id, token file, certificate or key.
const EXIT_INVALID: u8 = 2;

/// How long a TLS handshake may take before the connection is dropped.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(10);

const USAGE: &str = "usage: forwarder --config <file> --run-id <id>";

fn main() -> ExitCode {
    let loaded = parse_args(std::env::args_os().skip(1)).and_then(|(path, id)| {
        let config = Config::load(&path).map_err(|e| e.to_string())?;
        let run_id = config::run_id(&id).map_err(|e| e.to_string())?;
        let run_id = HeaderValue::from_str(&run_id).map_err(|e| e.to_string())?;
        Ok((config, run_id))
    });
    let (config, run_id) = match loaded {
        Ok(loaded) => loaded,
        Err(reason) => return fail(EXIT_INVALID, "invalid_config", &reason),
    };
    let token = match CredentialFile::open(config.token_file.clone(), CredentialHeader::Bearer) {
        Ok(token) => token,
        Err(error) => return fail(EXIT_INVALID, "invalid_token", error.reason()),
    };
    let acceptor = match tls::acceptor(&config.tls) {
        Ok(acceptor) => acceptor,
        Err(error) => return fail(EXIT_INVALID, "invalid_tls", error.reason()),
    };
    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    runtime.block_on(serve(config, run_id, token, acceptor))
}

fn parse_args(mut args: impl Iterator<Item = OsString>) -> Result<(PathBuf, String), String> {
    let mut config = None;
    let mut run_id = None;
    while let Some(flag) = args.next() {
        let slot = if flag == "--config" {
            &mut config
        } else if flag == "--run-id" {
            &mut run_id
        } else {
            return Err(USAGE.into());
        };
        match (slot.is_none(), args.next()) {
            (true, Some(value)) => *slot = Some(value),
            _ => return Err(USAGE.into()),
        }
    }
    match (config, run_id.map(OsString::into_string)) {
        (Some(config), Some(Ok(run_id))) => Ok((PathBuf::from(config), run_id)),
        _ => Err(USAGE.into()),
    }
}

fn fail(code: u8, event: &str, reason: &str) -> ExitCode {
    log::event(event, [("reason", reason.into())]);
    ExitCode::from(code)
}

async fn serve(
    config: Config,
    run_id: HeaderValue,
    token: CredentialFile,
    acceptor: TlsAcceptor,
) -> ExitCode {
    let client = match amp_hop::messages::client() {
        Ok(client) => client,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    let listener = match TcpListener::bind(config.listen).await {
        Ok(listener) => listener,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    let (Ok(mut terminate), Ok(mut interrupt)) = (
        signal(SignalKind::terminate()),
        signal(SignalKind::interrupt()),
    ) else {
        return fail(
            EXIT_START_FAILED,
            "start_failed",
            "cannot install signal handlers",
        );
    };
    let addr = listener
        .local_addr()
        .map(|a| a.to_string())
        .unwrap_or_default();
    let forwarder = Arc::new(Forwarder::new(config.pii_service, run_id, token, client));
    log::event(
        "listening",
        [("addr", addr.into()), ("run_id", forwarder.run_id().into())],
    );
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let Ok((stream, _)) = accepted else { continue };
                let forwarder = Arc::clone(&forwarder);
                let acceptor = acceptor.clone();
                tokio::spawn(async move {
                    let handshake = tokio::time::timeout(HANDSHAKE_TIMEOUT, acceptor.accept(stream));
                    let Ok(Ok(stream)) = handshake.await else {
                        // Not TLS, a client that does not trust the certificate, or too
                        // slow: only this connection ends.
                        log::event("tls_handshake_failed", []);
                        return;
                    };
                    let service = service_fn(move |request| {
                        let forwarder = Arc::clone(&forwarder);
                        async move {
                            Ok::<_, std::convert::Infallible>(forwarder.handle(request).await)
                        }
                    });
                    // A connection that fails (the agent went away, say) ends only itself.
                    let _ = http1::Builder::new()
                        .serve_connection(TokioIo::new(stream), service)
                        .await;
                });
            }
            _ = terminate.recv() => break,
            _ = interrupt.recv() => break,
        }
    }
    log::event("stopped", []);
    ExitCode::from(EXIT_STOPPED)
}
