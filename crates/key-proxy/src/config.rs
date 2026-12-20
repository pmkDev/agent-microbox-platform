//! The key proxy's configuration: a TOML file, validated when it is loaded.

use std::net::SocketAddr;
use std::path::{Path, PathBuf};

use amp_hop::config::{self, ConfigError};
pub use amp_hop::credential::CredentialHeader;
use serde::Deserialize;

/// The validated configuration.
#[derive(Debug)]
pub struct Config {
    /// Address to listen on, e.g. `0.0.0.0:8080`.
    pub listen: SocketAddr,
    pub upstream: Upstream,
    /// None for an upstream that needs no credential (Ollama): then nothing is injected.
    pub credential: Option<Credential>,
    /// The kill switch's file (`amp kill`); None: the proxy has no kill switch.
    pub kill_switch: Option<PathBuf>,
}

/// Where model calls are forwarded to.
#[derive(Debug)]
pub struct Upstream {
    /// Name in log lines, e.g. `mock`, `ollama`, `anthropic`.
    pub name: String,
    /// Base URL without a path or a trailing slash, e.g. `https://api.anthropic.com`.
    pub base: String,
    /// Whether the upstream supports `POST /v1/messages/count_tokens`.
    pub count_tokens: bool,
}

/// Where the credential comes from and how it is sent.
#[derive(Debug)]
pub struct Credential {
    /// Mounted file holding the credential; re-read when it changes.
    pub file: PathBuf,
    pub header: CredentialHeader,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawConfig {
    listen: SocketAddr,
    upstream: RawUpstream,
    credential: Option<RawCredential>,
    kill_switch: Option<RawKillSwitch>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawUpstream {
    name: String,
    url: String,
    count_tokens: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawCredential {
    file: PathBuf,
    header: CredentialHeader,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawKillSwitch {
    file: PathBuf,
}

impl Config {
    /// Reads and validates the configuration file at `path`.
    pub fn load(path: &Path) -> Result<Self, ConfigError> {
        let raw: RawConfig = config::read_toml(path)?;
        if raw.upstream.name.is_empty() {
            return Err(ConfigError("upstream.name: must not be empty".into()));
        }
        Ok(Self {
            listen: raw.listen,
            upstream: Upstream {
                name: raw.upstream.name,
                base: config::base_url("upstream.url", &raw.upstream.url)?,
                count_tokens: raw.upstream.count_tokens,
            },
            credential: raw.credential.map(|credential| Credential {
                file: credential.file,
                header: credential.header,
            }),
            kill_switch: raw.kill_switch.map(|kill_switch| kill_switch.file),
        })
    }
}
