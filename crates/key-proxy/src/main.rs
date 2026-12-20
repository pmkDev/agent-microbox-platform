//! AMP's key proxy: the only component that holds the model credential.
//!
//! `key-proxy --config <file>` listens for the Messages API, forwards `POST /v1/messages`
//! (and `POST /v1/messages/count_tokens` where the upstream supports it) to the configured
//! upstream with its own credential in place of the caller's (or with none, for an
//! upstream such as Ollama that needs none), and streams the answer back unchanged. See the crate's README for configuration, log lines and exit codes.

mod config;
mod proxy;
mod usage;

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use amp_hop::credential::CredentialFile;
use amp_hop::log;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper_util::rt::TokioIo;
use tokio::net::TcpListener;
use tokio::signal::unix::{SignalKind, signal};

use crate::config::Config;
use crate::proxy::Proxy;

/// Stopped by SIGTERM or SIGINT.
const EXIT_STOPPED: u8 = 0;
/// Could not start: listen address unavailable, no TLS roots, signal handlers.
const EXIT_START_FAILED: u8 = 1;
/// Invalid command line, configuration or credential file.
const EXIT_INVALID: u8 = 2;

fn main() -> ExitCode {
    let config = match parse_args().and_then(|path| Config::load(&path).map_err(|e| e.to_string()))
    {
        Ok(config) => config,
        Err(reason) => return fail(EXIT_INVALID, "invalid_config", &reason),
    };
    let credential = match &config.credential {
        None => None,
        Some(credential) => {
            match CredentialFile::open(credential.file.clone(), credential.header) {
                Ok(credential) => Some(credential),
                Err(error) => return fail(EXIT_INVALID, "invalid_credential", error.reason()),
            }
        }
    };
    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    runtime.block_on(serve(config, credential))
}

fn parse_args() -> Result<PathBuf, String> {
    let mut args = std::env::args_os().skip(1);
    match (args.next(), args.next(), args.next()) {
        (Some(flag), Some(path), None) if flag == "--config" => Ok(PathBuf::from(path)),
        _ => Err("usage: key-proxy --config <file>".into()),
    }
}

fn fail(code: u8, event: &str, reason: &str) -> ExitCode {
    log::event(event, [("reason", reason.into())]);
    ExitCode::from(code)
}

async fn serve(config: Config, credential: Option<CredentialFile>) -> ExitCode {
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
    log::event(
        "listening",
        [
            ("addr", addr.into()),
            ("upstream", config.upstream.name.as_str().into()),
        ],
    );
    let proxy = Arc::new(Proxy::new(config.upstream, credential, client));
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let Ok((stream, _)) = accepted else { continue };
                let proxy = Arc::clone(&proxy);
                tokio::spawn(async move {
                    let service = service_fn(move |request| {
                        let proxy = Arc::clone(&proxy);
                        async move { Ok::<_, std::convert::Infallible>(proxy.handle(request).await) }
                    });
                    // A connection that fails (the caller went away, say) ends only itself.
                    let _ = http1::Builder::new().serve_connection(TokioIo::new(stream), service).await;
                });
            }
            _ = terminate.recv() => break,
            _ = interrupt.recv() => break,
        }
    }
    log::event("stopped", []);
    ExitCode::from(EXIT_STOPPED)
}
