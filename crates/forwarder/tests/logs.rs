//! Log lines say what happened (method, path, status, latency, upstream, run id) and
//! nothing else: no headers, no bodies, never the service-account token or the agent's
//! credential.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::collections::BTreeSet;

use support::{
    AGENT_SECRET, ASK, Answer, COUNT_TOKENS, Forwarder, MESSAGES, PiiService, SA_TOKEN,
    agent_headers, json_response, request,
};

const ROTATED: &str = "dummy-sa-token-0001";

fn keys(line: &serde_json::Value) -> BTreeSet<String> {
    line.as_object().unwrap().keys().cloned().collect()
}

#[tokio::test]
async fn request_log_lines_carry_only_metadata() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("log-lines", &pii.url);

    forwarder
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;
    forwarder
        .send(request("POST", "/v1/models", &agent_headers(), ASK))
        .await;

    let lines = forwarder.events("request", 2).await;
    let expected: BTreeSet<String> = [
        "event",
        "method",
        "path",
        "status",
        "latency_ms",
        "upstream",
        "run_id",
    ]
    .map(String::from)
    .into();
    for line in &lines {
        assert_eq!(keys(line), expected, "{line}");
        assert_eq!(line["run_id"], "run-0001");
        assert!(line["latency_ms"].is_u64());
    }
    assert_eq!(
        (
            &lines[0]["path"],
            &lines[0]["status"],
            &lines[0]["upstream"]
        ),
        (&MESSAGES.into(), &200.into(), &"pii-service".into())
    );
    assert_eq!(
        (&lines[1]["path"], &lines[1]["status"]),
        (&"/v1/models".into(), &404.into())
    );
    assert!(lines[1]["upstream"].is_null());
    let listening = &forwarder.events("listening", 1).await[0];
    assert_eq!(listening["run_id"], "run-0001");
}

#[tokio::test]
async fn no_token_or_agent_credential_appears_in_any_log_line_or_response() {
    const UNAUTHORIZED: &str =
        r#"{"type":"error","error":{"type":"authentication_error","message":"not a forwarder"}}"#;
    let pii = PiiService::replying().await;
    let rejecting = PiiService::start(|_| json_response(401, UNAUTHORIZED)).await;
    let forwarder = Forwarder::start("no-leak", &pii.url);
    let rejected = Forwarder::start("no-leak-rejected", &rejecting.url);
    let unreachable = Forwarder::start("no-leak-unreachable", "http://127.0.0.1:9");
    let headers = agent_headers();

    let mut answers: Vec<Answer> = Vec::new();
    for (forwarder, method, path) in [
        (&forwarder, "POST", MESSAGES),
        (&forwarder, "POST", COUNT_TOKENS),
        (&forwarder, "GET", MESSAGES),
        (&forwarder, "POST", "/v1/models"),
        (&rejected, "POST", MESSAGES),
        (&unreachable, "POST", MESSAGES),
    ] {
        answers.push(forwarder.send(request(method, path, &headers, ASK)).await);
    }
    // A rotation, a broken rotation and a failed handshake log too.
    std::fs::write(forwarder.dir.join("token"), ROTATED).unwrap();
    answers.push(
        forwarder
            .send(request("POST", MESSAGES, &headers, ASK))
            .await,
    );
    std::fs::write(rejected.dir.join("token"), "").unwrap();
    answers.push(
        rejected
            .send(request("POST", MESSAGES, &headers, ASK))
            .await,
    );
    let _ = tokio::net::TcpStream::connect(forwarder.addr)
        .await
        .unwrap();

    let statuses: Vec<u16> = answers.iter().map(|a| a.status).collect();
    assert_eq!(statuses, [200, 200, 405, 404, 401, 502, 200, 401]);
    for answer in &answers {
        let everything = answer.everything();
        for secret in [SA_TOKEN, ROTATED, AGENT_SECRET] {
            assert!(
                !everything.contains(secret),
                "a response shows {secret}: {everything}"
            );
        }
    }
    forwarder.events("request", 5).await;
    forwarder.events("credential_reloaded", 1).await;
    forwarder.events("tls_handshake_failed", 1).await;
    rejected.events("credential_reload_failed", 1).await;
    unreachable.events("request", 1).await;
    for (name, forwarder) in [
        ("forwarder", &forwarder),
        ("rejected", &rejected),
        ("unreachable", &unreachable),
    ] {
        let logs = forwarder.logs();
        assert!(!logs.is_empty());
        for line in logs {
            for secret in [SA_TOKEN, ROTATED, AGENT_SECRET] {
                assert!(!line.contains(secret), "{name} logged {secret}: {line}");
            }
            serde_json::from_str::<serde_json::Value>(&line)
                .unwrap_or_else(|_| panic!("{name} wrote a line that is not JSON: {line}"));
        }
    }
}

/// A response that says how many PII values the request held, as the PII service tells a
/// forwarder.
fn counted(count: &'static str) -> hyper::Response<support::UpBody> {
    let mut response = json_response(200, support::MESSAGE_REPLY);
    response.headers_mut().insert(
        "x-amp-pii-detections",
        hyper::header::HeaderValue::from_static(count),
    );
    response
}

#[tokio::test]
async fn the_pii_services_detection_count_is_logged_and_never_reaches_the_agent() {
    let five = PiiService::start(|_| counted("5")).await;
    let invalid = PiiService::start(|_| counted("-1")).await;
    let forwarder = Forwarder::start("pii-count", &five.url);
    let garbled = Forwarder::start("pii-count-invalid", &invalid.url);

    let answer = forwarder
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;
    let garbled_answer = garbled
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;

    assert_eq!((answer.status, garbled_answer.status), (200, 200));
    // The count is the run's record, not the agent's.
    assert!(!answer.headers.contains_key("x-amp-pii-detections"));
    assert!(!garbled_answer.headers.contains_key("x-amp-pii-detections"));
    let line = &forwarder.events("request", 1).await[0];
    assert_eq!(line["pii_detections"], 5);
    // Anything but a count is not logged as one.
    let line = &garbled.events("request", 1).await[0];
    assert!(line.get("pii_detections").is_none(), "{line}");
}
