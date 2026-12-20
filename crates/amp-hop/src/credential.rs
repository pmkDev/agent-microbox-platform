//! A credential read from a mounted file, held as a [`Secret`], re-read when the file
//! changes so whoever rotates it (a token refresher, the kubelet) needs no restart.

use std::fs::Metadata;
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;
use std::sync::Mutex;

use amp_secret::Secret;
use hyper::header::{AUTHORIZATION, HeaderName, HeaderValue};
use serde::Deserialize;
use zeroize::Zeroizing;

use crate::log;

/// How the credential is sent on.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
pub enum CredentialHeader {
    /// `x-api-key: <credential>`, for an API key.
    #[serde(rename = "x-api-key")]
    ApiKey,
    /// `authorization: Bearer <credential>`, for a short-lived token.
    #[serde(rename = "authorization")]
    Bearer,
}

/// Why a credential file cannot be used. Never carries the file's content; its message is
/// the reason a log line names.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum CredentialError {
    #[error("unreadable")]
    Unreadable,
    #[error("empty")]
    Empty,
    /// Not a single token of visible ASCII characters.
    #[error("malformed")]
    Malformed,
}

impl CredentialError {
    /// The reason in a log line: `unreadable`, `empty` or `malformed`.
    pub fn reason(self) -> &'static str {
        match self {
            Self::Unreadable => "unreadable",
            Self::Empty => "empty",
            Self::Malformed => "malformed",
        }
    }
}

/// What identifies a version of the file: a rotation changes at least one of these.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Stamp {
    dev: u64,
    ino: u64,
    len: u64,
    mtime: (i64, i64),
    ctime: (i64, i64),
}

impl Stamp {
    fn of(metadata: &Metadata) -> Self {
        Self {
            dev: metadata.dev(),
            ino: metadata.ino(),
            len: metadata.len(),
            mtime: (metadata.mtime(), metadata.mtime_nsec()),
            ctime: (metadata.ctime(), metadata.ctime_nsec()),
        }
    }
}

struct Loaded {
    stamp: Stamp,
    value: Secret<String>,
}

/// The credential file and the last good credential read from it.
pub struct CredentialFile {
    path: PathBuf,
    header: CredentialHeader,
    loaded: Mutex<Loaded>,
}

impl CredentialFile {
    /// Reads the credential at `path`. Fails if the file has no usable credential, so a
    /// hop never starts without one.
    pub fn open(path: PathBuf, header: CredentialHeader) -> Result<Self, CredentialError> {
        let loaded = read(&path)?;
        Ok(Self {
            path,
            header,
            loaded: Mutex::new(loaded),
        })
    }

    /// The header to send on, built from the current credential. If the file
    /// changed, it is read again first; if the new content is unusable, the last good
    /// credential stays in use and the failure is logged.
    pub fn header(&self) -> (HeaderName, HeaderValue) {
        // A poisoned lock only means another request panicked mid-reload; the stored
        // credential is still a complete, valid value.
        let mut loaded = self
            .loaded
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let changed = std::fs::metadata(&self.path).map(|m| Stamp::of(&m) != loaded.stamp);
        if changed.unwrap_or(true) {
            match read(&self.path) {
                Ok(fresh) => {
                    if fresh.value.expose() != loaded.value.expose() {
                        log::event("credential_reloaded", []);
                    }
                    *loaded = fresh;
                }
                Err(error) => {
                    log::event(
                        "credential_reload_failed",
                        [("reason", error.reason().into())],
                    );
                }
            }
        }
        let secret = loaded.value.expose();
        match self.header {
            CredentialHeader::ApiKey => (HeaderName::from_static("x-api-key"), sensitive(secret)),
            CredentialHeader::Bearer => {
                let bearer = Zeroizing::new(format!("Bearer {secret}"));
                (AUTHORIZATION, sensitive(&bearer))
            }
        }
    }
}

fn read(path: &PathBuf) -> Result<Loaded, CredentialError> {
    let file = std::fs::File::open(path).map_err(|_| CredentialError::Unreadable)?;
    let stamp = file
        .metadata()
        .map(|m| Stamp::of(&m))
        .map_err(|_| CredentialError::Unreadable)?;
    let mut bytes = Zeroizing::new(Vec::new());
    std::io::Read::read_to_end(&mut &file, &mut bytes).map_err(|_| CredentialError::Unreadable)?;
    let token = bytes.trim_ascii();
    if token.is_empty() {
        return Err(CredentialError::Empty);
    }
    if !token.iter().all(|byte| byte.is_ascii_graphic()) {
        return Err(CredentialError::Malformed);
    }
    let value = token
        .iter()
        .map(|&byte| char::from(byte))
        .collect::<String>();
    Ok(Loaded {
        stamp,
        value: Secret::new(value),
    })
}

/// `value` as a header value marked sensitive, so hyper never prints it.
fn sensitive(value: &str) -> HeaderValue {
    // Every byte was checked to be visible ASCII when the file was read, and "Bearer "
    // adds only visible ASCII and a space, so this conversion cannot fail.
    #[allow(clippy::expect_used)]
    let mut header = HeaderValue::from_str(value).expect("a credential is visible ASCII");
    header.set_sensitive(true);
    header
}
