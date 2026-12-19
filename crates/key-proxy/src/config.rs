//! The key proxy's configuration: a TOML file, validated when it is loaded.

use std::fmt;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};

use hyper::Uri;
use serde::Deserialize;

/// The validated configuration.
#[derive(Debug)]
pub struct Config {
    /// Address to listen on, e.g. `0.0.0.0:8080`.
    pub listen: SocketAddr,
    pub upstream: Upstream,
    pub credential: Credential,
}

/// Where model calls are forwarded to.
#[derive(Debug)]
pub struct Upstream {
    /// Name in log lines, e.g. `mock`, `ollama`, `anthropic`.
    pub name: String,
    /// Base URL without a trailing slash, e.g. `https://api.anthropic.com`.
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

/// How the credential is sent to the upstream.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
pub enum CredentialHeader {
    /// `x-api-key: <credential>`, for an API key.
    #[serde(rename = "x-api-key")]
    ApiKey,
    /// `authorization: Bearer <credential>`, for a short-lived federated token.
    #[serde(rename = "authorization")]
    Bearer,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawConfig {
    listen: SocketAddr,
    upstream: RawUpstream,
    credential: RawCredential,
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

/// Why the configuration cannot be used.
#[derive(Debug)]
pub struct ConfigError(String);

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl Config {
    /// Reads and validates the configuration file at `path`.
    pub fn load(path: &Path) -> Result<Self, ConfigError> {
        let text = std::fs::read_to_string(path)
            .map_err(|error| ConfigError(format!("cannot read {}: {error}", path.display())))?;
        Self::parse(&text)
    }

    fn parse(text: &str) -> Result<Self, ConfigError> {
        let raw: RawConfig =
            toml::from_str(text).map_err(|error| ConfigError(error.to_string()))?;
        if raw.upstream.name.is_empty() {
            return Err(ConfigError("upstream.name: must not be empty".into()));
        }
        Ok(Self {
            listen: raw.listen,
            upstream: Upstream {
                name: raw.upstream.name,
                base: upstream_base(&raw.upstream.url)?,
                count_tokens: raw.upstream.count_tokens,
            },
            credential: Credential {
                file: raw.credential.file,
                header: raw.credential.header,
            },
        })
    }
}

/// `url` as a base to append request paths to: http or https, a host, no query, no
/// userinfo, no trailing slash.
fn upstream_base(url: &str) -> Result<String, ConfigError> {
    let invalid = |why: &str| ConfigError(format!("upstream.url: {why}"));
    let uri: Uri = url.parse().map_err(|_| invalid("not a URL"))?;
    match uri.scheme_str() {
        Some("http" | "https") => {}
        _ => return Err(invalid("the scheme must be http or https")),
    }
    let authority = uri
        .authority()
        .ok_or_else(|| invalid("a host is required"))?;
    if authority.as_str().contains('@') {
        return Err(invalid("credentials do not belong in the URL"));
    }
    if uri.query().is_some() {
        return Err(invalid("a query is not allowed"));
    }
    Ok(url.trim_end_matches('/').to_owned())
}
