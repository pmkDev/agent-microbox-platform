//! The forwarder's configuration: a TOML file shared by every run, and the run id, which
//! the run's Job passes on the command line. Both are validated when they are loaded.

use std::net::SocketAddr;
use std::path::{Path, PathBuf};

use amp_hop::config::{self, ConfigError};
use serde::Deserialize;

/// The validated configuration.
#[derive(Debug)]
pub struct Config {
    /// Loopback address to listen on, e.g. `127.0.0.1:8443`.
    pub listen: SocketAddr,
    pub tls: Tls,
    /// Base URL of the PII service without a trailing slash.
    pub pii_service: String,
    /// Mounted file holding the pod's projected service-account token.
    pub token_file: PathBuf,
}

/// The certificate the forwarder presents to the runtime, for `host.microsandbox.internal`.
#[derive(Debug)]
pub struct Tls {
    /// PEM certificate chain, the server's certificate first.
    pub certificate: PathBuf,
    /// PEM private key of that certificate.
    pub key: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawConfig {
    listen: SocketAddr,
    tls: RawTls,
    pii_service: RawPiiService,
    token: RawToken,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawTls {
    certificate: PathBuf,
    key: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawPiiService {
    url: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawToken {
    file: PathBuf,
}

impl Config {
    /// Reads and validates the configuration file at `path`.
    pub fn load(path: &Path) -> Result<Self, ConfigError> {
        let raw: RawConfig = config::read_toml(path)?;
        if !raw.listen.ip().is_loopback() {
            return Err(ConfigError(
                "listen: must be a loopback address; the box reaches the forwarder on the \
                 pod's loopback only"
                    .into(),
            ));
        }
        Ok(Self {
            listen: raw.listen,
            tls: Tls {
                certificate: raw.tls.certificate,
                key: raw.tls.key,
            },
            pii_service: config::base_url("pii_service.url", &raw.pii_service.url)?,
            token_file: raw.token.file,
        })
    }
}

/// The longest run id, as the PII service accepts it.
const MAX_RUN_ID: usize = 128;

/// A run id: 1 to 128 characters of `[A-Za-z0-9._:-]`, what the PII service accepts as a
/// session id.
pub fn run_id(value: &str) -> Result<String, ConfigError> {
    let valid = !value.is_empty()
        && value.len() <= MAX_RUN_ID
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._:-".contains(&byte));
    if valid {
        Ok(value.to_owned())
    } else {
        Err(ConfigError(
            "--run-id: 1 to 128 characters of A-Z, a-z, 0-9, '.', '_', ':' or '-'".into(),
        ))
    }
}
