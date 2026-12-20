//! The key proxy fails closed: without a valid configuration and a usable credential it
//! does not start, and it says why without printing the credential.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{DUMMY_SECRET, KeyProxy, config, run_to_exit, test_dir};

const EXIT_START_FAILED: i32 = 1;
const EXIT_INVALID: i32 = 2;

#[test]
fn a_missing_credential_file_fails_closed_at_start() {
    let dir = test_dir("missing-credential");

    let (status, output) =
        run_to_exit(&dir, &config(&dir, "http://127.0.0.1:9", "x-api-key", true));

    assert_eq!(status.code(), Some(EXIT_INVALID), "{output}");
    assert!(
        output.contains(r#""event":"invalid_credential""#),
        "{output}"
    );
    assert!(output.contains(r#""reason":"unreadable""#), "{output}");
}

#[test]
fn a_malformed_credential_fails_closed_without_printing_it() {
    let dir = test_dir("malformed-credential");
    std::fs::write(
        dir.join("credential"),
        format!("{DUMMY_SECRET} {DUMMY_SECRET}\n"),
    )
    .unwrap();

    let (status, output) =
        run_to_exit(&dir, &config(&dir, "http://127.0.0.1:9", "x-api-key", true));

    assert_eq!(status.code(), Some(EXIT_INVALID), "{output}");
    assert!(output.contains(r#""reason":"malformed""#), "{output}");
    assert!(!output.contains(DUMMY_SECRET), "{output}");
}

#[test]
fn an_empty_credential_file_fails_closed_at_start() {
    let dir = test_dir("empty-credential");
    std::fs::write(dir.join("credential"), "\n").unwrap();

    let (status, output) =
        run_to_exit(&dir, &config(&dir, "http://127.0.0.1:9", "x-api-key", true));

    assert_eq!(status.code(), Some(EXIT_INVALID), "{output}");
    assert!(output.contains(r#""reason":"empty""#), "{output}");
}

#[test]
fn an_invalid_configuration_fails_at_start() {
    let dir = test_dir("invalid-config");
    std::fs::write(dir.join("credential"), DUMMY_SECRET).unwrap();
    let valid = config(&dir, "http://127.0.0.1:9", "x-api-key", true);

    for (name, broken) in [
        (
            "unknown key",
            valid.replace("count_tokens", "verbose = true\ncount_tokens"),
        ),
        (
            "unknown header",
            valid.replace(r#"header = "x-api-key""#, r#"header = "cookie""#),
        ),
        (
            "not http",
            valid.replace("http://127.0.0.1:9", "file:///etc/passwd"),
        ),
        (
            "userinfo",
            valid.replace(
                "http://127.0.0.1:9",
                "http://user:dummy-secret-0000@127.0.0.1:9",
            ),
        ),
        (
            "query",
            valid.replace("http://127.0.0.1:9", "http://127.0.0.1:9/?key=1"),
        ),
        // Request paths are appended to the base: a path of its own would move the
        // Messages API somewhere the allowlist does not name.
        (
            "path",
            valid.replace("http://127.0.0.1:9", "http://127.0.0.1:9/elsewhere"),
        ),
        (
            "missing upstream",
            valid.replace("[upstream]", "[elsewhere]"),
        ),
        // Without the table the proxy injects nothing; a table that is there is complete.
        (
            "credential without header",
            valid.replace(r#"header = "x-api-key""#, ""),
        ),
        (
            "credential without file",
            valid.replace("file = ", "elsewhere = "),
        ),
    ] {
        let (status, output) = run_to_exit(&dir, &broken);
        assert_eq!(status.code(), Some(EXIT_INVALID), "{name}: {output}");
        assert!(
            output.contains(r#""event":"invalid_config""#),
            "{name}: {output}"
        );
    }
}

#[test]
fn an_unavailable_listen_address_fails_at_start() {
    let dir = test_dir("listen-taken");
    std::fs::write(dir.join("credential"), DUMMY_SECRET).unwrap();
    let taken = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = taken.local_addr().unwrap().port();
    let config = config(&dir, "http://127.0.0.1:9", "x-api-key", true)
        .replace("127.0.0.1:0", &format!("127.0.0.1:{port}"));

    let (status, output) = run_to_exit(&dir, &config);

    assert_eq!(status.code(), Some(EXIT_START_FAILED), "{output}");
    assert!(output.contains(r#""event":"start_failed""#), "{output}");
}

#[test]
fn sigterm_stops_the_proxy_with_exit_code_0() {
    let mut proxy = KeyProxy::start("sigterm", "http://127.0.0.1:9", DUMMY_SECRET);

    let status = proxy.terminate();

    assert_eq!(status.code(), Some(0));
}
