//! The two files: the identity token the kubelet writes, and the credential the key proxy
//! reads.

use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

use amp_secret::Secret;
use zeroize::Zeroizing;

/// A service-account token is about a kilobyte.
const MAX_IDENTITY: u64 = 64 * 1024;

/// The identity token in `path`; None when it is missing, empty or not one token of visible
/// ASCII.
pub fn read_identity(path: &Path) -> Option<Secret<String>> {
    // Pre-sized to the limit, so that reading never reallocates and leaves no unwiped copy.
    let mut bytes = Zeroizing::new(Vec::with_capacity(MAX_IDENTITY as usize + 1));
    let file = File::open(path).ok()?;
    file.take(MAX_IDENTITY).read_to_end(&mut bytes).ok()?;
    let token = bytes.trim_ascii();
    if token.is_empty() || !token.iter().all(u8::is_ascii_graphic) {
        return None;
    }
    Some(Secret::new(std::str::from_utf8(token).ok()?.to_owned()))
}

/// Puts `token` into `path`: a new file only this user can read, renamed over the old one,
/// so that the key proxy never reads half a token.
pub fn write_credential(path: &Path, token: &Secret<String>) -> io::Result<()> {
    let fresh = path.with_extension("new");
    // Left over when the container was killed in between.
    match std::fs::remove_file(&fresh) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
        _ => {}
    }
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&fresh)?;
    file.write_all(token.expose().as_bytes())?;
    file.write_all(b"\n")?;
    std::fs::rename(&fresh, path)
}

/// Whether there is a credential in `path`.
pub fn has_credential(path: &Path) -> bool {
    std::fs::metadata(path).is_ok_and(|metadata| metadata.len() > 0)
}
