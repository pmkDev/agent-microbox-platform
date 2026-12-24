//! The token refresher as the key proxy's pod runs it (docs/real-claude.md): the pod's
//! identity token in, a short-lived Anthropic token out, and neither of them anywhere else.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::os::unix::fs::PermissionsExt;
use std::time::Duration;

use serde_json::json;
use support::{
    Endpoint, ORGANIZATION, RULE, Refresher, SERVICE_ACCOUNT, accepted, command, config, refused,
    test_dir, until,
};
use tokio::net::TcpListener;

fn fixture(name: &str) -> String {
    let path = format!("{}/tests/fixtures/{name}", env!("CARGO_MANIFEST_DIR"));
    std::fs::read_to_string(path).unwrap().trim_end().to_owned()
}

#[tokio::test]
async fn it_exchanges_the_identity_token_as_anthropic_documents_it() {
    let endpoint = Endpoint::start(vec![accepted(1, 900)]).await;
    let refresher = Refresher::start("exchange", &endpoint.url, Some("jwt-dummy-1\n"));

    until("a credential", || refresher.credential().is_some()).await;

    assert_eq!(
        endpoint.exchanges(),
        [json!({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": "jwt-dummy-1",
            "federation_rule_id": RULE,
            "organization_id": ORGANIZATION,
            "service_account_id": SERVICE_ACCOUNT,
        })]
    );
    assert_eq!(refresher.credential().unwrap(), "sk-ant-oat01-dummy-0001\n");
    let mode = std::fs::metadata(refresher.credential_path())
        .unwrap()
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);
    // Replaced in one step: nothing else is left in the volume the key proxy reads.
    let files = std::fs::read_dir(refresher.dir.join("shared")).unwrap();
    assert_eq!(files.count(), 1);
}

#[tokio::test]
async fn it_names_the_workspace_when_the_rule_covers_several() {
    let endpoint = Endpoint::start(vec![accepted(1, 900)]).await;
    let dir = test_dir("workspace");
    let mut text = config(&dir, &endpoint.url);
    text.push_str("workspace_id = \"wrkspc_dummy0000\"\n");
    std::fs::write(dir.join("config.toml"), text).unwrap();
    std::fs::write(dir.join("token"), "jwt-dummy-1").unwrap();
    let mut child = command(&dir).spawn().unwrap();

    until("an exchange", || !endpoint.exchanges().is_empty()).await;
    child.kill().unwrap();
    child.wait().unwrap();

    assert_eq!(endpoint.exchanges()[0]["workspace_id"], "wrkspc_dummy0000");
}

#[tokio::test]
async fn before_the_token_expires_it_exchanges_the_next_identity_token() {
    // Two seconds: due at half its lifetime.
    let endpoint = Endpoint::start(vec![accepted(1, 2), accepted(2, 900)]).await;
    let refresher = Refresher::start("rotation", &endpoint.url, Some("jwt-dummy-1"));
    until("the first token", || refresher.credential().is_some()).await;

    refresher.rotate_identity("jwt-dummy-2");
    until("the second token", || {
        refresher.credential().as_deref() == Some("sk-ant-oat01-dummy-0002\n")
    })
    .await;

    assert_eq!(endpoint.assertions(), ["jwt-dummy-1", "jwt-dummy-2"]);
}

#[tokio::test]
async fn an_accepted_identity_token_is_never_presented_again() {
    // Anthropic accepts each one once; the kubelet decides when the next one is there.
    let endpoint = Endpoint::start(vec![accepted(1, 1)]).await;
    let mut refresher = Refresher::start("spent", &endpoint.url, Some("jwt-dummy-1"));

    until("that it waits", || {
        !refresher.events("waiting_for_identity_token").is_empty()
    })
    .await;
    tokio::time::sleep(Duration::from_secs(6)).await; // past the next try

    assert_eq!(endpoint.assertions(), ["jwt-dummy-1"]);
    assert_eq!(refresher.credential().unwrap(), "sk-ant-oat01-dummy-0001\n");
    assert!(refresher.is_running());
    // Said once, not at every try.
    assert_eq!(refresher.events("waiting_for_identity_token").len(), 1);
}

#[tokio::test]
async fn after_a_refused_first_exchange_it_stays_up_and_waits_for_the_next_identity_token() {
    let endpoint =
        Endpoint::start(vec![refused(401, "authentication_error"), accepted(1, 900)]).await;
    let mut refresher = Refresher::start("refused", &endpoint.url, Some("jwt-dummy-1"));

    until("that it waits", || {
        !refresher.events("waiting_for_identity_token").is_empty()
    })
    .await;
    assert!(refresher.is_running());
    assert_eq!(endpoint.assertions(), ["jwt-dummy-1"]);
    assert_eq!(refresher.credential(), None);

    refresher.rotate_identity("jwt-dummy-2");
    until("a credential", || refresher.credential().is_some()).await;
    assert_eq!(endpoint.assertions(), ["jwt-dummy-1", "jwt-dummy-2"]);
}

#[tokio::test]
async fn an_identity_token_anthropic_did_not_judge_is_presented_again() {
    for (name, status) in [("busy-429", 429), ("busy-503", 503)] {
        let endpoint =
            Endpoint::start(vec![refused(status, "overloaded_error"), accepted(1, 900)]).await;
        let refresher = Refresher::start(name, &endpoint.url, Some("jwt-dummy-1"));

        until("a credential", || refresher.credential().is_some()).await;

        assert_eq!(endpoint.assertions(), ["jwt-dummy-1", "jwt-dummy-1"]);
    }
}

#[tokio::test]
async fn it_keeps_trying_while_anthropic_is_unreachable() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    drop(listener);
    let refresher = Refresher::start(
        "unreachable",
        &format!("http://{address}"),
        Some("jwt-dummy-1"),
    );
    until("a failure", || {
        !refresher.events("refresh_failed").is_empty()
    })
    .await;
    assert!(refresher.logs().contains(&fixture("unreachable.jsonl")));

    let listener = TcpListener::bind(address).await.unwrap();
    let _endpoint = Endpoint::on(listener, vec![accepted(1, 900)]);
    until("a credential", || refresher.credential().is_some()).await;
}

#[tokio::test]
async fn it_waits_for_an_identity_token_that_is_missing_or_empty() {
    let endpoint = Endpoint::start(vec![accepted(1, 900)]).await;
    for (name, identity) in [("missing", None), ("empty", Some(" \n"))] {
        let refresher = Refresher::start(name, &endpoint.url, identity);
        until("a failure", || {
            !refresher.events("refresh_failed").is_empty()
        })
        .await;
        assert_eq!(
            refresher.events("refresh_failed")[0]["step"],
            "identity_token"
        );

        refresher.rotate_identity("jwt-dummy-1");
        until("a credential", || refresher.credential().is_some()).await;
    }
}

/// `deploy/upstream.sh` reads these lines; its tests feed it the same files
/// (packages/amp-cli/tests/test_upstream_script.py).
#[tokio::test]
async fn a_refusal_is_logged_as_the_switch_reads_it() {
    for (name, status, kind, line) in [
        ("log-401", 401, "authentication_error", "refused.jsonl"),
        ("log-400", 400, "invalid_request_error", "unknown-ids.jsonl"),
    ] {
        let endpoint = Endpoint::start(vec![refused(status, kind)]).await;
        let refresher = Refresher::start(name, &endpoint.url, Some("jwt-dummy-1"));
        until("a failure", || !refresher.logs().is_empty()).await;

        assert_eq!(refresher.logs()[0], fixture(line));
    }
}

#[tokio::test]
async fn an_answer_it_cannot_use_leaves_the_credential_alone() {
    let token = |token: &str, expires_in: i64| {
        let body = json!({"access_token": token, "expires_in": expires_in});
        (200, body.to_string())
    };
    for (name, reply) in [
        ("not-json", (200, "<html>".to_owned())),
        ("no-token", (200, r#"{"expires_in": 900}"#.to_owned())),
        ("two-lines", token("sk-ant-oat01\nx", 900)),
        ("empty-token", token("", 900)),
        ("no-lifetime", token("sk-ant-oat01-dummy", 0)),
        ("huge", (200, "x".repeat(1024 * 1024))),
        // Never followed: the identity token goes to the configured host only.
        ("redirect", (302, String::new())),
    ] {
        let endpoint = Endpoint::start(vec![reply]).await;
        let mut refresher = Refresher::start(name, &endpoint.url, Some("jwt-dummy-1"));
        until(name, || !refresher.events("refresh_failed").is_empty()).await;

        assert_eq!(refresher.credential(), None, "{name}");
        assert_eq!(endpoint.exchanges().len(), 1, "{name}");
        assert!(refresher.is_running(), "{name}");
    }
}

#[tokio::test]
async fn neither_token_ever_appears_in_a_log_line() {
    // An endpoint that echoes the identity token in its errors, then accepts.
    let echo = r#"{"error": {"type": "jwt-dummy-1", "message": "jwt-dummy-1"}}"#;
    let endpoint = Endpoint::start(vec![
        (503, echo.to_owned()),
        (429, "jwt-dummy-1".to_owned()),
        accepted(1, 900),
    ])
    .await;
    let mut refresher = Refresher::start("no-leak", &endpoint.url, Some("jwt-dummy-1"));
    until("a token", || {
        !refresher.events("token_refreshed").is_empty()
    })
    .await;
    assert!(refresher.terminate().success());

    let logs = refresher.logs().join("\n");
    assert!(logs.contains("refresh_failed") && logs.contains("stopped"));
    assert!(!logs.contains("jwt-dummy"), "{logs}");
    assert!(!logs.contains("sk-ant"), "{logs}");
    assert_eq!(
        refresher.events("token_refreshed"),
        [json!({"event": "token_refreshed", "expires_in": 900})]
    );
}

/// The pod's startup probe, in an image without a shell.
#[tokio::test]
async fn check_says_whether_there_is_a_credential() {
    let dir = test_dir("check");
    std::fs::write(dir.join("config.toml"), config(&dir, "http://127.0.0.1:9")).unwrap();
    let ready = || command(&dir).arg("--check").status().unwrap().success();

    assert!(!ready());
    std::fs::write(dir.join("shared/credential"), "").unwrap();
    assert!(!ready());
    std::fs::write(dir.join("shared/credential"), "dummy-secret-0000\n").unwrap();
    assert!(ready());
}

#[test]
fn an_invalid_configuration_stops_it_at_start() {
    let valid = |name: &str| {
        let dir = test_dir(name);
        let text = config(&dir, "https://api.anthropic.com");
        (dir, text)
    };
    for (name, from, to) in [
        ("unknown-key", "[exchange]", "surprise = 1\n[exchange]"),
        ("no-rule", RULE, ""),
        ("bad-url", "https://api.anthropic.com", "ftp://example.com"),
        ("url-path", "api.anthropic.com", "api.anthropic.com/v1"),
    ] {
        let (dir, text) = valid(name);
        std::fs::write(dir.join("config.toml"), text.replacen(from, to, 1)).unwrap();
        let output = command(&dir).output().unwrap();
        assert_eq!(output.status.code(), Some(2), "{name}");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("invalid_config"),
            "{name}"
        );
    }
}
