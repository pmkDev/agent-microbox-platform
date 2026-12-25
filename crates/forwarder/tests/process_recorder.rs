//! The box's process recorder registers with the forwarder and reports to it, over the same
//! port (agent-microbox's docs/process-recorder.md, protocol 1). Without that the agent does
//! not start. The records go nowhere yet.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{Answer, Forwarder, PiiService, SA_TOKEN, request};

const REGISTER: &str = "/process-recorder/v1/register";
const RECORDS: &str = "/process-recorder/v1/records";
const START: &str = r#"{"records":[{"type":"start","seq":1,"time_ms":1,"pid":2,"ppid":1,"uid":0,"parent":0,"replaced":false,"exe":"/usr/bin/setpriv","argv":["setpriv","dummy-command-line-0000"],"argv_truncated":false}]}"#;

async fn post(forwarder: &Forwarder, path: &str, key: Option<&str>, body: &str) -> Answer {
    let bearer = key.map(|key| format!("Bearer {key}"));
    let headers: Vec<(&str, &str)> = bearer
        .iter()
        .map(|bearer| ("authorization", bearer.as_str()))
        .collect();
    forwarder.send(request("POST", path, &headers, body)).await
}

async fn register(forwarder: &Forwarder) -> String {
    let answer = post(forwarder, REGISTER, None, r#"{"protocol":1,"new":"field"}"#).await;
    assert_eq!(answer.status, 201);
    // The recorder reads no chunked answer.
    assert_eq!(
        answer.headers["content-length"].to_str().unwrap(),
        answer.body.len().to_string()
    );
    let body: serde_json::Value = serde_json::from_slice(&answer.body).unwrap();
    body["key"].as_str().unwrap().to_owned()
}

#[tokio::test]
async fn the_recorder_registers_once_and_reports_with_its_key() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder", &pii.url);

    let key = register(&forwarder).await;

    assert!((16..=512).contains(&key.len()), "{} characters", key.len());
    assert!(key.bytes().all(|byte| byte.is_ascii_graphic()));
    for _ in 0..2 {
        let accepted = post(&forwarder, RECORDS, Some(&key), START).await;
        assert_eq!(accepted.status, 204);
        assert!(accepted.body.is_empty());
    }
    assert!(pii.received().is_empty(), "a record left the pod");
}

#[tokio::test]
async fn nobody_registers_after_the_recorder() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-again", &pii.url);
    let key = register(&forwarder).await;

    let again = post(&forwarder, REGISTER, None, r#"{"protocol":1}"#).await;

    assert_eq!(again.status, 409);
    assert!(!again.everything().contains(&key));
    // The first registration still holds.
    let accepted = post(&forwarder, RECORDS, Some(&key), START).await;
    assert_eq!(accepted.status, 204);
}

/// The agent can reach the forwarder and may even bring it down. Its restart must not let it
/// take the recorder's place.
#[tokio::test]
async fn nobody_registers_after_the_recorder_when_the_forwarder_has_restarted() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-restart", &pii.url);
    let key = register(&forwarder).await;

    let forwarder = forwarder.restarted();
    let agent = post(&forwarder, REGISTER, None, r#"{"protocol":1}"#).await;

    assert_eq!(agent.status, 409);
    // The recorder goes on with its key.
    let accepted = post(&forwarder, RECORDS, Some(&key), START).await;
    assert_eq!(accepted.status, 204);
    let invented = post(&forwarder, RECORDS, Some(&"0".repeat(64)), START).await;
    assert_eq!(invented.status, 401);
}

/// It ended while it wrote down whom it registered: nobody is the recorder then, so the run
/// ends, and nobody can become it.
#[tokio::test]
async fn a_registration_that_was_not_kept_whole_is_nobodys() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-half", &pii.url);
    let key = register(&forwarder).await;
    let file = forwarder.dir.join("recorder/registration");
    let kept = std::fs::read(&file).unwrap();
    assert!(!String::from_utf8_lossy(&kept).contains(&key));
    std::fs::write(&file, &kept[..7]).unwrap();

    let forwarder = forwarder.restarted();

    let again = post(&forwarder, REGISTER, None, r#"{"protocol":1}"#).await;
    let record = post(&forwarder, RECORDS, Some(&key), START).await;
    assert_eq!((again.status, record.status), (409, 401));
}

#[tokio::test]
async fn a_record_without_the_key_is_refused() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-key", &pii.url);
    let before = post(&forwarder, RECORDS, Some(""), START).await;
    let key = register(&forwarder).await;
    let wrong = format!("{}x", &key[..key.len() - 1]);

    let mut refused = vec![before];
    for key in [
        None,
        Some(""),
        Some(wrong.as_str()),
        Some(&key[..16]),
        Some(SA_TOKEN),
    ] {
        refused.push(post(&forwarder, RECORDS, key, START).await);
    }

    assert!(refused.iter().all(|answer| answer.status == 401));
}

#[tokio::test]
async fn an_unknown_protocol_is_refused_and_registers_nobody() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-protocol", &pii.url);

    for body in [r#"{"protocol":2}"#, "{}", "not json", r#"{"protocol":"1"}"#] {
        assert_eq!(
            post(&forwarder, REGISTER, None, body).await.status,
            400,
            "{body}"
        );
    }
    // Just above the limit of 4 KiB: the forwarder does not read on, and a client that is
    // still writing then loses its connection before it reads the answer.
    let long = format!(r#"{{"protocol":1,"long":"{}"}}"#, "x".repeat(4 * 1024));
    assert_eq!(post(&forwarder, REGISTER, None, &long).await.status, 413);

    register(&forwarder).await;
}

#[tokio::test]
async fn records_of_16_mib_are_taken_and_more_is_refused() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-large", &pii.url);
    let key = register(&forwarder).await;
    let limit = 16 * 1024 * 1024;

    let largest = post(&forwarder, RECORDS, Some(&key), &"x".repeat(limit)).await;
    let larger = post(&forwarder, RECORDS, Some(&key), &"x".repeat(limit + 1)).await;

    assert_eq!((largest.status, larger.status), (204, 413));
}

#[tokio::test]
async fn every_run_has_a_key_of_its_own_and_it_is_in_no_log_line_nor_is_a_command_line() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-logs", &pii.url);
    let other = Forwarder::start("recorder-logs-other", &pii.url);
    let key = register(&forwarder).await;

    assert_ne!(key, register(&other).await);
    post(&forwarder, RECORDS, Some(&key), START).await;
    post(&forwarder, RECORDS, Some("wrong"), START).await;

    let refused = &forwarder.events("process_recorder_refused", 1).await[0];
    assert_eq!(
        (&refused["status"], &refused["path"]),
        (&401.into(), &RECORDS.into())
    );
    let registered = forwarder.events("process_recorder_registered", 1).await;
    assert_eq!(registered[0]["run_id"], "run-0001");
    let logs = forwarder.logs().join("\n");
    assert!(!logs.contains(&key));
    assert!(!logs.contains("dummy-command-line-0000"));
}
