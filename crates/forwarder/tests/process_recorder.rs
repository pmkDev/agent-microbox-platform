//! The box's process recorder registers with the forwarder and reports to it, over the same
//! port (agent-microbox's docs/process-recorder.md, protocol 1). Without that the agent does
//! not start. What it reports goes to the PII service, for the run log.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{
    Answer, Forwarder, MESSAGE_REPLY, PiiService, RUN_ID, SA_TOKEN, json_response, request,
};

const REGISTER: &str = "/process-recorder/v1/register";
const RECORDS: &str = "/process-recorder/v1/records";
/// Where they go.
const PROCESS_RECORDS: &str = "/amp/v1/process-records";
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
    let received = pii.received();
    assert_eq!(received.len(), 2);
    for request in received {
        assert_eq!(request.method, "POST");
        assert_eq!(request.path_and_query, PROCESS_RECORDS);
        assert_eq!(request.body, START);
        // As the run's forwarder, and without the recorder's key.
        assert_eq!(request.headers["x-run-id"], RUN_ID);
        assert_eq!(
            request.headers["authorization"],
            format!("Bearer {SA_TOKEN}")
        );
        assert!(!format!("{:?}", request.headers).contains(&key));
    }
}

/// The recorder repeats a report after a 5xx for 30 seconds, and ends the run after anything
/// else: only what repeating cannot change may be that.
#[tokio::test]
async fn a_record_that_was_not_stored_is_never_confirmed() {
    for (from_the_pii_service, to_the_recorder) in [
        (401, 503),
        (404, 503),
        (429, 503),
        (500, 503),
        (503, 503),
        (400, 400),
        (403, 403),
        (413, 413),
    ] {
        let pii = PiiService::start(move |_| json_response(from_the_pii_service, "{}")).await;
        let forwarder = Forwarder::start(&format!("recorder-{from_the_pii_service}"), &pii.url);
        let key = register(&forwarder).await;

        let answer = post(&forwarder, RECORDS, Some(&key), START).await;

        assert_eq!(answer.status, to_the_recorder, "{from_the_pii_service}");
        let refused = &forwarder.events("process_recorder_refused", 1).await[0];
        assert_eq!(refused["upstream_status"], from_the_pii_service);
    }

    let forwarder = Forwarder::start("recorder-unreachable", "http://127.0.0.1:9");
    let key = register(&forwarder).await;
    assert_eq!(
        post(&forwarder, RECORDS, Some(&key), START).await.status,
        503
    );
}

/// What the agent can send: it has no key, whatever else it tries.
#[tokio::test]
async fn nothing_the_agent_sends_as_a_record_reaches_the_pii_service() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("recorder-agent", &pii.url);
    register(&forwarder).await;

    for path in [RECORDS, PROCESS_RECORDS, "/amp/v1/run-log"] {
        for key in [None, Some("dummy-secret-0000"), Some(SA_TOKEN)] {
            let answer = post(&forwarder, path, key, START).await;
            assert!([401, 404].contains(&answer.status), "{path} {key:?}");
        }
    }

    assert!(pii.received().is_empty());
    let answer = forwarder
        .send(request("POST", "/v1/messages", &[], START))
        .await;
    assert_eq!(answer.body, MESSAGE_REPLY);
    assert_eq!(pii.received()[0].path_and_query, "/v1/messages");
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
    let sizes: Vec<_> = pii.received().iter().map(|r| r.body.len()).collect();
    assert_eq!(sizes, [limit]);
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
