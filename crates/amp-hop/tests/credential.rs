//! A credential file that cannot be used fails with a typed error, a standard error that
//! names only why, never the file's content.

#![allow(clippy::unwrap_used, clippy::expect_used)]

use std::path::{Path, PathBuf};

use amp_hop::credential::{CredentialError, CredentialFile, CredentialHeader};

const DUMMY_SECRET: &str = "dummy-secret-0000";

fn test_file(name: &str, content: Option<&str>) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("amp-hop-credential")
        .join(name);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("credential");
    if let Some(content) = content {
        std::fs::write(&path, content).unwrap();
    }
    path
}

fn open_error(path: PathBuf) -> CredentialError {
    match CredentialFile::open(path, CredentialHeader::ApiKey) {
        Ok(_) => panic!("the credential file was accepted"),
        Err(error) => error,
    }
}

#[test]
fn an_unusable_credential_is_a_standard_error_that_names_only_why() {
    for (name, content, reason) in [
        ("missing", None, "unreadable"),
        ("empty", Some(" \n"), "empty"),
        (
            "malformed",
            Some(&*format!("{DUMMY_SECRET} {DUMMY_SECRET}")),
            "malformed",
        ),
    ] {
        let error = open_error(test_file(name, content));
        assert_eq!(error.reason(), reason, "{name}");

        let error: Box<dyn std::error::Error + Send + Sync + 'static> = Box::new(error);
        assert_eq!(error.to_string(), reason, "{name}");
        assert!(error.source().is_none(), "{name}");
        assert!(!format!("{error:?}").contains(DUMMY_SECRET), "{name}");
    }
}
