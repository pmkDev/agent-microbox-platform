//! AMP's forwarder: next to microbox in a run's pod
//! ([ADR-0002](../../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)).
//!
//! `forwarder --config <file> --run-id <id> --recorder-dir <dir>` listens on loopback for the
//! Messages API over TLS, as the box reaches it through agent-microbox's host-service entry.
//! It drops every credential the agent sends, adds `X-Run-Id` and the pod's projected
//! service-account token, forwards to the PII service, and streams the answer back unchanged.
//! It also takes the reports of the box's process recorder, without which no agent starts, and
//! passes them on to the PII service for the run log. See the crate's README for configuration,
//! log lines and exit codes.

mod config;
mod forward;
mod pii_service;
mod recorder;
mod tls;

use std::ffi::OsString;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use amp_hop::credential::{CredentialFile, CredentialHeader};
use amp_hop::log;
use amp_hop::serve::{self, EXIT_INVALID, EXIT_START_FAILED, fail};
use hyper::header::HeaderValue;
use tokio_rustls::TlsAcceptor;

use crate::config::Config;
use crate::forward::Forwarder;
use crate::pii_service::PiiService;
use crate::recorder::{ProcessRecorder, Registration};

/// How long a TLS handshake may take before the connection is dropped.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(10);

const USAGE: &str = "usage: forwarder --config <file> --run-id <id> --recorder-dir <dir>";

fn main() -> ExitCode {
    let loaded = parse_args(std::env::args_os().skip(1)).and_then(|arguments| {
        let config = Config::load(&arguments.config).map_err(|e| e.to_string())?;
        let run_id = config::run_id(&arguments.run_id).map_err(|e| e.to_string())?;
        let run_id = HeaderValue::from_str(&run_id).map_err(|e| e.to_string())?;
        let registration = Registration::open(&arguments.recorder_dir)
            .map_err(|e| format!("--recorder-dir: {e}"))?;
        Ok((config, run_id, registration))
    });
    let (config, run_id, registration) = match loaded {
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
    runtime.block_on(run(config, run_id, registration, token, acceptor))
}

struct Arguments {
    config: PathBuf,
    run_id: String,
    recorder_dir: PathBuf,
}

fn parse_args(mut args: impl Iterator<Item = OsString>) -> Result<Arguments, String> {
    let mut config = None;
    let mut run_id = None;
    let mut recorder_dir = None;
    while let Some(flag) = args.next() {
        let slot = if flag == "--config" {
            &mut config
        } else if flag == "--run-id" {
            &mut run_id
        } else if flag == "--recorder-dir" {
            &mut recorder_dir
        } else {
            return Err(USAGE.into());
        };
        match (slot.is_none(), args.next()) {
            (true, Some(value)) => *slot = Some(value),
            _ => return Err(USAGE.into()),
        }
    }
    match (config, run_id.map(OsString::into_string), recorder_dir) {
        (Some(config), Some(Ok(run_id)), Some(recorder_dir)) => Ok(Arguments {
            config: config.into(),
            run_id,
            recorder_dir: recorder_dir.into(),
        }),
        _ => Err(USAGE.into()),
    }
}

async fn run(
    config: Config,
    run_id: HeaderValue,
    registration: Registration,
    token: CredentialFile,
    acceptor: TlsAcceptor,
) -> ExitCode {
    let client = match amp_hop::messages::client() {
        Ok(client) => client,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    let pii_service = Arc::new(PiiService::new(config.pii_service, run_id, token, client));
    let random = rustls::crypto::aws_lc_rs::default_provider().secure_random;
    let recorder = ProcessRecorder::new(Arc::clone(&pii_service), random, registration);
    let fields = [("run_id", pii_service.run_id().into())];
    let forwarder = Arc::new(Forwarder::new(Arc::clone(&pii_service), recorder));
    serve::serve(config.listen, fields, move |stream| {
        let forwarder = Arc::clone(&forwarder);
        let acceptor = acceptor.clone();
        async move {
            let handshake = tokio::time::timeout(HANDSHAKE_TIMEOUT, acceptor.accept(stream));
            let Ok(Ok(stream)) = handshake.await else {
                // Not TLS, a client that does not trust the certificate, or too slow: only
                // this connection ends.
                log::event("tls_handshake_failed", []);
                return;
            };
            // What the runtime negotiated: `http/1.1`, or null when it offered no ALPN.
            let alpn = stream
                .get_ref()
                .1
                .alpn_protocol()
                .map(|protocol| String::from_utf8_lossy(protocol).into_owned());
            log::event("tls_established", [("alpn", alpn.into())]);
            serve::http1(stream, forwarder).await;
        }
    })
    .await
}
