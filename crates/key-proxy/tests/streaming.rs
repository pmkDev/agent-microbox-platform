//! Responses pass through as they arrive: no buffering, no change to a single byte.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::sync::Mutex;
use std::time::Duration;

use http_body_util::BodyExt;
use hyper::Response;
use hyper::body::Bytes;
use support::{
    ASK, ChannelBody, DUMMY_SECRET, KeyProxy, MESSAGES, Upstream, caller_headers, client, request,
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

/// An upstream whose single SSE response is fed by the returned sender.
async fn streaming_upstream() -> (Upstream, mpsc::UnboundedSender<Bytes>) {
    let (sender, receiver) = mpsc::unbounded_channel();
    let receiver = Mutex::new(Some(receiver));
    let upstream = Upstream::start(move |_| {
        let receiver = receiver
            .lock()
            .unwrap()
            .take()
            .expect("one streaming request");
        Response::builder()
            .header("content-type", "text/event-stream")
            .header("cache-control", "no-cache")
            .body(ChannelBody(receiver).boxed())
            .unwrap()
    })
    .await;
    (upstream, sender)
}

#[tokio::test]
async fn streaming_is_not_buffered() {
    let (upstream, events) = streaming_upstream().await;
    let proxy = KeyProxy::start("streaming", &upstream.url, DUMMY_SECRET);
    events.send(Bytes::from_static(FIRST.as_bytes())).unwrap();

    let response = tokio::time::timeout(
        Duration::from_secs(5),
        client().request(request(
            "POST",
            &proxy.url(MESSAGES),
            &caller_headers(),
            ASK,
        )),
    )
    .await
    .expect("no response head while the upstream was still streaming")
    .unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    let mut body = response.into_body();

    // The upstream has sent one event and is still open: it must arrive anyway.
    let mut received = Vec::new();
    while received.len() < FIRST.len() {
        let frame = tokio::time::timeout(Duration::from_secs(5), body.frame())
            .await
            .expect("the first event did not arrive while the upstream was still streaming")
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
}
