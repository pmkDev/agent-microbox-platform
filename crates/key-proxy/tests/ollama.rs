//! Ollama as the upstream: it needs no credential and has no `count_tokens`. The key proxy
//! then holds no credential and injects none, still drops every credential a caller
//! sends, and refuses `count_tokens` without forwarding it.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use http_body_util::{BodyExt, Full};
use hyper::Response;
use hyper::body::Bytes;
use support::{
    ASK, CALLER_SECRET, COUNT_TOKENS, KeyProxy, MESSAGES, Recorded, Upstream, caller_headers,
    config_without_credential, json_response, request, send,
};

/// Every request header that can carry a credential, by name.
const CREDENTIAL_HEADERS: [&str; 5] = [
    "authorization",
    "x-api-key",
    "proxy-authorization",
    "cookie",
    "x-goog-api-key",
];

const STREAM: &str = concat!(
    "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"gpt-oss:20b\",\"content\":[],\"stop_reason\":null,\"stop_sequence\":null,\"usage\":{\"input_tokens\":0,\"output_tokens\":0}}}\n\n",
    "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"The user greets.\"}}\n\n",
    "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
    "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"Hello!\"}}\n\n",
    "event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":1}\n\n",
    "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"input_tokens\":70,\"output_tokens\":12}}\n\n",
    "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
);

/// Answers like Ollama's Anthropic-compatible API: JSON for a plain request, SSE for a
/// streamed one, and gin's plain-text 404 for a path it does not serve.
fn ollama_like(recorded: &Recorded) -> Response<support::UpBody> {
    if !recorded.path_and_query.starts_with(MESSAGES)
        || recorded.path_and_query.starts_with(COUNT_TOKENS)
    {
        return Response::builder()
            .status(404)
            .header("content-type", "text/plain")
            .body(Full::new(Bytes::from_static(b"404 page not found")).boxed())
            .unwrap();
    }
    if String::from_utf8_lossy(&recorded.body).contains(r#""stream":true"#) {
        return Response::builder()
            .header("content-type", "text/event-stream")
            .body(Full::new(Bytes::from_static(STREAM.as_bytes())).boxed())
            .unwrap();
    }
    json_response(200, support::MESSAGE_REPLY)
}

fn assert_no_credential(recorded: &Recorded) {
    for name in CREDENTIAL_HEADERS {
        assert!(
            !recorded.headers.contains_key(name),
            "{name} reached the upstream"
        );
    }
    for (name, value) in &recorded.headers {
        let value = String::from_utf8_lossy(value.as_bytes());
        assert!(
            !value.contains(CALLER_SECRET),
            "the caller's credential reached the upstream in {name}"
        );
    }
}

#[tokio::test]
async fn without_a_credential_the_upstream_gets_none_and_never_the_callers() {
    let upstream = Upstream::start(ollama_like).await;
    let proxy = KeyProxy::start_with("ollama-no-credential", "unused", |_| {
        config_without_credential(&upstream.url)
    });

    let answer = send(request(
        "POST",
        &proxy.url("/v1/messages?beta=true"),
        &caller_headers(),
        ASK,
    ))
    .await;

    assert_eq!(answer.status, 200, "{}", answer.everything());
    let received = upstream.received();
    assert_eq!(received.len(), 1);
    assert_no_credential(&received[0]);
    assert_eq!(received[0].path_and_query, "/v1/messages?beta=true");
    assert_eq!(received[0].body, ASK, "the body is forwarded unchanged");
    assert_eq!(received[0].headers["anthropic-version"], "2023-06-01");
    assert!(!answer.everything().contains(CALLER_SECRET));
}

#[tokio::test]
async fn without_a_credential_a_stream_passes_through_unchanged() {
    let upstream = Upstream::start(ollama_like).await;
    let proxy = KeyProxy::start_with("ollama-stream", "unused", |_| {
        config_without_credential(&upstream.url)
    });
    let streamed = ASK.replace(r#""max_tokens":16"#, r#""max_tokens":16,"stream":true"#);

    let answer = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        &streamed,
    ))
    .await;

    assert_eq!(answer.status, 200);
    assert_eq!(answer.headers["content-type"], "text/event-stream");
    assert_eq!(
        answer.body, STREAM,
        "the stream, thinking block included, is unchanged"
    );
    assert_no_credential(&upstream.received()[0]);
    let logged = proxy.events("request", 1).await;
    assert_eq!(logged[0]["upstream"], "ollama");
    assert_eq!(logged[0]["input_tokens"], 70);
    assert_eq!(logged[0]["output_tokens"], 12);
}

#[tokio::test]
async fn count_tokens_never_reaches_ollama_and_gets_a_messages_api_404() {
    let upstream = Upstream::start(ollama_like).await;
    let proxy = KeyProxy::start_with("ollama-count-tokens", "unused", |_| {
        config_without_credential(&upstream.url)
    });

    for path in [COUNT_TOKENS, "/v1/messages/count_tokens?beta=true"] {
        let answer = send(request("POST", &proxy.url(path), &caller_headers(), ASK)).await;

        assert_eq!(answer.status, 404, "{path}");
        assert_eq!(answer.headers["content-type"], "application/json", "{path}");
        let body: serde_json::Value = serde_json::from_slice(&answer.body).unwrap();
        assert_eq!(body["type"], "error", "{path}: {body}");
        assert_eq!(body["error"]["type"], "not_found_error", "{path}: {body}");
    }
    let wrong_method = send(request(
        "GET",
        &proxy.url(COUNT_TOKENS),
        &caller_headers(),
        "",
    ))
    .await;
    assert_eq!(
        wrong_method.status, 404,
        "an unsupported path is unknown, whatever the method"
    );

    assert!(
        upstream.received().is_empty(),
        "count_tokens reached the upstream: {:?}",
        upstream.received()
    );
}
