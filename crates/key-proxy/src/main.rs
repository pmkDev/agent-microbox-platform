//! AMP's key proxy: the only component that holds the model credential.
//!
//! `key-proxy --config <file>` listens for the Messages API, forwards `POST /v1/messages`
//! (and `POST /v1/messages/count_tokens` where the upstream supports it) to the configured
//! upstream with its own credential in place of the caller's (or with none, for an
//! upstream such as Ollama that needs none), and streams the answer back unchanged. See the crate's README for configuration, log lines and exit codes.

mod config;
mod kill_switch;
mod proxy;
mod usage;

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use amp_hop::credential::CredentialFile;
use amp_hop::serve::{self, EXIT_INVALID, EXIT_START_FAILED, fail};

use crate::config::Config;
use crate::kill_switch::KillSwitch;
use crate::proxy::Proxy;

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
    let kill_switch = match config.kill_switch.clone().map(KillSwitch::open).transpose() {
        Ok(kill_switch) => kill_switch,
        Err(error) => return fail(EXIT_INVALID, "invalid_kill_switch", &error.to_string()),
    };
    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    runtime.block_on(run(config, credential, kill_switch))
}

fn parse_args() -> Result<PathBuf, String> {
    let mut args = std::env::args_os().skip(1);
    match (args.next(), args.next(), args.next()) {
        (Some(flag), Some(path), None) if flag == "--config" => Ok(PathBuf::from(path)),
        _ => Err("usage: key-proxy --config <file>".into()),
    }
}

async fn run(
    config: Config,
    credential: Option<CredentialFile>,
    kill_switch: Option<KillSwitch>,
) -> ExitCode {
    let client = match amp_hop::messages::client() {
        Ok(client) => client,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    let fields = [("upstream", config.upstream.name.as_str().into())];
    let proxy = Arc::new(Proxy::new(config.upstream, credential, kill_switch, client));
    serve::serve(config.listen, fields, move |stream| {
        serve::http1(stream, Arc::clone(&proxy))
    })
    .await
}
