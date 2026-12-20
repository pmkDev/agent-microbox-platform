//! What identifies a version of a watched file (a credential, the kill switch), so a hop
//! re-reads it only when it changed.

use std::fs::Metadata;
use std::os::unix::fs::MetadataExt;

/// A rotation changes at least one of these: a rename or a Kubernetes volume's `..data`
/// swap the inode, a rewrite in place the size or the times.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Stamp {
    dev: u64,
    ino: u64,
    len: u64,
    mtime: (i64, i64),
    ctime: (i64, i64),
}

impl Stamp {
    pub fn of(metadata: &Metadata) -> Self {
        Self {
            dev: metadata.dev(),
            ino: metadata.ino(),
            len: metadata.len(),
            mtime: (metadata.mtime(), metadata.mtime_nsec()),
            ctime: (metadata.ctime(), metadata.ctime_nsec()),
        }
    }
}
