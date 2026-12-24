//! The refresher's configuration: a TOML file, validated when it is loaded. It holds IDs
//! and paths, no secret.

use std::path::{Path, PathBuf};

use amp_hop::config::{self, ConfigError};
use serde::Deserialize;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    /// The pod's projected service-account token, which the kubelet replaces.
    pub identity_token_file: PathBuf,
    /// Where the Anthropic token goes, for the key proxy to read.
    pub credential_file: PathBuf,
    pub exchange: Exchange,
}

/// Where the exchange happens, and the federation rule Anthropic evaluates.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Exchange {
    /// Base URL, e.g. `https://api.anthropic.com`.
    pub url: String,
    pub federation_rule_id: String,
    pub organization_id: String,
    pub service_account_id: Option<String>,
    /// Needed when the rule covers more than one workspace.
    pub workspace_id: Option<String>,
}

impl Config {
    /// Reads and validates the configuration file at `path`.
    pub fn load(path: &Path) -> Result<Self, ConfigError> {
        let mut config: Self = config::read_toml(path)?;
        let exchange = &mut config.exchange;
        exchange.url = config::base_url("exchange.url", &exchange.url)?;
        for (name, value) in [
            ("federation_rule_id", Some(&exchange.federation_rule_id)),
            ("organization_id", Some(&exchange.organization_id)),
            ("service_account_id", exchange.service_account_id.as_ref()),
            ("workspace_id", exchange.workspace_id.as_ref()),
        ] {
            if value.is_some_and(String::is_empty) {
                return Err(ConfigError(format!("exchange.{name}: must not be empty")));
            }
        }
        Ok(config)
    }
}
