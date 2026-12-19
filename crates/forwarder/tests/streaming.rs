//! The PII service's answer passes back as it arrives: no buffering, no change to a single
//! byte, errors included.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::sync::Mutex;
use std::time::Duration;

use http_body_util::BodyExt;
use hyper::Response;
use hyper::body::Bytes;
use support::{
    ASK, ChannelBody, Forwarder, MESSAGES, PiiService, agent_headers, json_response, request,
};
use tokio::sync::mpsc;

const FIRST: &str = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"m\",\"content\":[],\"stop_reason\":null,\"stop_sequence\":null,\"usage\":{\"input_tokens\":25,\"output_tokens\":1}}}\n\n";
const REST: [&str; 5] = [
    "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"Hello\"}}\n\n",
    "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
    "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":40}}\n\n",
    "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
];

/// A PII service whose single SSE response is fed by the returned sender.
async fn streaming_pii_service() -> (PiiService, mpsc::UnboundedSender<Bytes>) {
    let (sender, receiver) = mpsc::unbounded_channel();
    let receiver = Mutex::new(Some(receiver));
    let pii = PiiService::start(move |_| {
        let receiver = receiver
            .lock()
            .unwrap()
            .take()
            .expect("one streaming request");
        Response::builder()
            .header("content-type", "text/event-stream")
            .header("cache-control", "no-cache")
            .header("set-cookie", "pii=1")
            .body(ChannelBody(receiver).boxed())
            .unwrap()
    })
    .await;
    (pii, sender)
}

#[tokio::test]
async fn streaming_is_not_buffered() {
    let (pii, events) = streaming_pii_service().await;
    let forwarder = Forwarder::start("streaming", &pii.url);
    events.send(Bytes::from_static(FIRST.as_bytes())).unwrap();

    let response = tokio::time::timeout(
        Duration::from_secs(5),
        forwarder.open(request("POST", MESSAGES, &agent_headers(), ASK)),
    )
    .await
    .expect("no response head while the PII service was still streaming");
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    assert_eq!(response.headers()["cache-control"], "no-cache");
    assert!(!response.headers().contains_key("set-cookie"));
    let mut body = response.into_body();

    // The PII service has sent one event and is still open: it must arrive anyway.
    let mut received = Vec::new();
    while received.len() < FIRST.len() {
        let frame = tokio::time::timeout(Duration::from_secs(5), body.frame())
            .await
            .expect("the first event did not arrive while the PII service was still streaming")
            .unwrap()
            .unwrap();
        received.extend_from_slice(&frame.into_data().unwrap());
    }
    assert_eq!(received, FIRST.as_bytes());

    for event in REST {
        events.send(Bytes::from_static(event.as_bytes())).unwrap();
    }
    drop(events);
    received.extend_from_slice(&body.collect().await.unwrap().to_bytes());
    assert_eq!(
        String::from_utf8(received).unwrap(),
        FIRST.to_owned() + &REST.concat()
    );
    let line = &forwarder.events("request", 1).await[0];
    assert_eq!(line["status"], 200);
    assert_eq!(line["upstream"], "pii-service");
}

#[tokio::test]
async fn errors_from_the_pii_service_pass_through_unchanged() {
    const LIMITED: &str =
        r#"{"type":"error","error":{"type":"rate_limit_error","message":"session limit"}}"#;
    let pii = PiiService::start(|_| {
        let mut response = json_response(429, LIMITED);
        response
            .headers_mut()
            .insert("retry-after", "3".parse().unwrap());
        response
            .headers_mut()
            .insert("request-id", "req_1".parse().unwrap());
        response
    })
    .await;
    let forwarder = Forwarder::start("pii-errors", &pii.url);

    let answer = forwarder
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;

    assert_eq!(answer.status, 429);
    assert_eq!(answer.body, LIMITED);
    assert_eq!(answer.headers["retry-after"], "3");
    assert_eq!(answer.headers["request-id"], "req_1");
}

#[tokio::test]
async fn an_unreachable_pii_service_is_a_bad_gateway() {
    // Nothing listens on port 9 (discard) on loopback in a test environment.
    let forwarder = Forwarder::start("unreachable", "http://127.0.0.1:9");

    let answer = forwarder
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;

    assert_eq!(answer.status, 502);
    let body: serde_json::Value = serde_json::from_slice(&answer.body).unwrap();
    assert_eq!(body["error"]["type"], "api_error");
    let line = &forwarder.events("request", 1).await[0];
    assert_eq!(line["status"], 502);
}
