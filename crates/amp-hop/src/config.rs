//! What a hop's configuration loading shares: the error, reading a TOML file, and the one
//! rule for a base URL that request paths are appended to.

use std::path::Path;

use hyper::Uri;
use serde::de::DeserializeOwned;

/// Why the configuration cannot be used. The message says what is wrong and where, never
/// a credential: a hop's configuration names credential files, it holds none.
#[derive(Debug, thiserror::Error)]
#[error("{0}")]
pub struct ConfigError(pub String);

/// Reads the TOML file at `path` into `T`; its own validation follows.
pub fn read_toml<T: DeserializeOwned>(path: &Path) -> Result<T, ConfigError> {
    let text = std::fs::read_to_string(path)
        .map_err(|error| ConfigError(format!("cannot read {}: {error}", path.display())))?;
    toml::from_str(&text).map_err(|error| ConfigError(error.to_string()))
}

/// `url` as a base to append request paths to: http or https, a host, no path, no query,
/// no userinfo; a trailing slash is dropped. `field` names the key in error messages.
///
/// A path is refused because the hop appends the request's path to the base: a base path
/// would move the Messages API somewhere the allowlist does not name.
pub fn base_url(field: &str, url: &str) -> Result<String, ConfigError> {
    let invalid = |why: &str| ConfigError(format!("{field}: {why}"));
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
    if !matches!(uri.path(), "" | "/") {
        return Err(invalid("a path is not allowed"));
    }
    if uri.query().is_some() {
        return Err(invalid("a query is not allowed"));
    }
    Ok(url.trim_end_matches('/').to_owned())
}
