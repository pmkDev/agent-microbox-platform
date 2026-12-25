//! The forwarder fails closed: without a valid configuration, run id, token and
//! certificate it does not start, and it says why without printing the token or the key.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{Forwarder, SA_TOKEN, arguments, config, prepare, run_to_exit, test_dir};

const EXIT_START_FAILED: i32 = 1;
const EXIT_INVALID: i32 = 2;

const PII: &str = "http://127.0.0.1:9";

fn run(dir: &std::path::Path, config_toml: &str, run_id: &str) -> (Option<i32>, String) {
    let path = prepare(dir, config_toml);
    let (status, output) = run_to_exit(&arguments(path.to_str().unwrap(), run_id));
    (status.code(), output)
}

#[test]
fn an_invalid_configuration_fails_at_start() {
    let dir = test_dir("invalid-config");
    let valid = config(&dir, PII);

    for (name, broken) in [
        (
            "unknown key",
            valid.replace("[token]", "[token]\nverbose = true"),
        ),
        ("not loopback", valid.replace("127.0.0.1:0", "0.0.0.0:0")),
        (
            "pod address",
            valid.replace("127.0.0.1:0", "10.42.0.7:8443"),
        ),
        ("not http", valid.replace(PII, "file:///etc/passwd")),
        (
            "userinfo",
            valid.replace(PII, "http://user:dummy-secret-0000@127.0.0.1:9"),
        ),
        ("path", valid.replace(PII, "http://127.0.0.1:9/elsewhere")),
        ("query", valid.replace(PII, "http://127.0.0.1:9/?key=1")),
        ("missing tls", valid.replace("[tls]", "[elsewhere]")),
        ("missing token", valid.replace("[token]", "[elsewhere]")),
    ] {
        let (code, output) = run(&dir, &broken, "run-0001");
        assert_eq!(code, Some(EXIT_INVALID), "{name}: {output}");
        assert!(
            output.contains(r#""event":"invalid_config""#),
            "{name}: {output}"
        );
    }
}

#[test]
fn an_invalid_command_line_or_run_id_fails_at_start() {
    let dir = test_dir("invalid-run-id");
    let path = prepare(&dir, &config(&dir, PII));
    let path = path.to_str().unwrap();
    let too_long = "r".repeat(129);

    let more = |more: &[&'static str]| [&arguments(path, "run-0001"), more].concat();

    for args in [
        vec!["--config", path],
        vec!["--run-id", "run-0001"],
        // Without its directory it could not know its recorder again after a restart.
        arguments(path, "run-0001")[..4].to_vec(),
        arguments(path, ""),
        arguments(path, "run 0001"),
        arguments(path, "run/0001"),
        arguments(path, "run-ü"),
        arguments(path, &too_long),
        more(&["--run-id", "b"]),
        more(&["--verbose"]),
        vec![
            "--config",
            path,
            "--run-id",
            "run-0001",
            "--recorder-dir",
            "/nowhere",
        ],
        vec![
            "--config",
            path,
            "--run-id",
            "run-0001",
            "--recorder-dir",
            path,
        ],
    ] {
        let (status, output) = run_to_exit(&args);
        assert_eq!(status.code(), Some(EXIT_INVALID), "{args:?}: {output}");
        assert!(
            output.contains(r#""event":"invalid_config""#),
            "{args:?}: {output}"
        );
    }
}

#[test]
fn a_missing_or_malformed_token_fails_closed_without_printing_it() {
    for (name, token, reason) in [
        ("token-missing", None, "unreadable"),
        ("token-empty", Some("\n"), "empty"),
        (
            "token-malformed",
            Some("dummy-sa-token-0000 dummy-sa-token-0000"),
            "malformed",
        ),
    ] {
        let dir = test_dir(name);
        let config_toml = config(&dir, PII);
        let path = prepare(&dir, &config_toml);
        match token {
            Some(token) => std::fs::write(dir.join("token"), token).unwrap(),
            None => std::fs::remove_file(dir.join("token")).unwrap(),
        }
        let (status, output) = run_to_exit(&arguments(path.to_str().unwrap(), "run-0001"));
        assert_eq!(status.code(), Some(EXIT_INVALID), "{name}: {output}");
        assert!(
            output.contains(r#""event":"invalid_token""#),
            "{name}: {output}"
        );
        assert!(
            output.contains(&format!(r#""reason":"{reason}""#)),
            "{name}: {output}"
        );
        assert!(!output.contains(SA_TOKEN), "{name}: {output}");
    }
}

#[test]
fn an_unusable_certificate_or_key_fails_at_start() {
    for (name, file, content, reason) in [
        ("cert-missing", "tls.crt", None, "certificate_unreadable"),
        ("cert-empty", "tls.crt", Some(""), "no_certificate"),
        ("key-missing", "tls.key", None, "key_unreadable"),
        ("key-is-cert", "tls.key", Some("ca.pem"), "key_unreadable"),
        ("key-mismatch", "tls.key", Some("ca.key"), "key_rejected"),
    ] {
        let dir = test_dir(name);
        let path = prepare(&dir, &config(&dir, PII));
        match content {
            None => std::fs::remove_file(dir.join(file)).unwrap(),
            Some("") => std::fs::write(dir.join(file), "").unwrap(),
            Some(other) => std::fs::copy(dir.join(other), dir.join(file))
                .map(|_| ())
                .unwrap(),
        }
        let (status, output) = run_to_exit(&arguments(path.to_str().unwrap(), "run-0001"));
        assert_eq!(status.code(), Some(EXIT_INVALID), "{name}: {output}");
        assert!(
            output.contains(r#""event":"invalid_tls""#),
            "{name}: {output}"
        );
        assert!(
            output.contains(&format!(r#""reason":"{reason}""#)),
            "{name}: {output}"
        );
        assert!(!output.contains("PRIVATE KEY"), "{name}: {output}");
    }
}

#[test]
fn an_unavailable_listen_address_fails_at_start() {
    let dir = test_dir("listen-taken");
    let taken = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = taken.local_addr().unwrap().port();
    let config_toml = config(&dir, PII).replace("127.0.0.1:0", &format!("127.0.0.1:{port}"));

    let (code, output) = run(&dir, &config_toml, "run-0001");

    assert_eq!(code, Some(EXIT_START_FAILED), "{output}");
    assert!(output.contains(r#""event":"start_failed""#), "{output}");
}

#[test]
fn sigterm_stops_the_forwarder_with_exit_code_0() {
    let mut forwarder = Forwarder::start("sigterm", PII);

    let status = forwarder.terminate();

    assert_eq!(status.code(), Some(0));
}
