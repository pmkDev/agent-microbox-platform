//! AMP's token refresher: how a local cluster uses real Claude without a stored key
//! (docs/real-claude.md, ADR-0006).
//!
//! `token-refresher --config <file>` runs beside the key proxy, in the same pod. It
//! exchanges the pod's identity token for a short-lived Anthropic token and puts that into
//! a file in a volume in memory that only the two containers mount, again and again before
//! it expires. `--check` exits 0 when the file holds a token: the pod's startup probe, in
//! an image without a shell. See the crate's README for configuration, log lines and exit
//! codes.

mod config;
mod due;
mod exchange;
mod files;
mod refresher;

use std::path::PathBuf;
use std::process::ExitCode;

use amp_hop::log;
use amp_hop::serve::{EXIT_INVALID, EXIT_START_FAILED, EXIT_STOPPED, fail};
use tokio::signal::unix::{SignalKind, signal};

use crate::config::Config;
use crate::refresher::Refresher;

fn main() -> ExitCode {
    let (config, check) = match parse_args()
        .and_then(|(path, check)| Ok((Config::load(&path).map_err(|e| e.to_string())?, check)))
    {
        Ok(parsed) => parsed,
        Err(reason) => return fail(EXIT_INVALID, "invalid_config", &reason),
    };
    if check {
        return ExitCode::from(u8::from(!files::has_credential(&config.credential_file)));
    }
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    runtime.block_on(run(config))
}

fn parse_args() -> Result<(PathBuf, bool), String> {
    let mut args = std::env::args_os().skip(1);
    match (args.next(), args.next(), args.next(), args.next()) {
        (Some(flag), Some(path), None, None) if flag == "--config" => Ok((path.into(), false)),
        (Some(flag), Some(path), Some(check), None) if flag == "--config" && check == "--check" => {
            Ok((path.into(), true))
        }
        _ => Err("usage: token-refresher --config <file> [--check]".into()),
    }
}

async fn run(config: Config) -> ExitCode {
    let start = || -> std::io::Result<_> {
        Ok((
            signal(SignalKind::terminate())?,
            signal(SignalKind::interrupt())?,
            Refresher::new(config)?,
        ))
    };
    let (mut terminate, mut interrupt, refresher) = match start() {
        Ok(started) => started,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    tokio::select! {
        () = refresher.run() => {}
        _ = terminate.recv() => {}
        _ = interrupt.recv() => {}
    }
    log::event("stopped", []);
    ExitCode::from(EXIT_STOPPED)
}
