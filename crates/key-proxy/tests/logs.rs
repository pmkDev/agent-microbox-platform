//! Log lines say what happened (method, path, status, latency, upstream, token counts) and
//! nothing else: no headers, no bodies, and never a credential.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use std::collections::BTreeSet;
use std::sync::Mutex;

use http_body_util::BodyExt;
use hyper::Response;
use hyper::body::Bytes;
use support::{
    ASK, Answer, CALLER_SECRET, COUNT_TOKENS, ChannelBody, DUMMY_SECRET, KeyProxy, MESSAGES,
    Upstream, caller_headers, config, json_response, request, send,
};
use tokio::sync::mpsc;

/// A tool call whose input has its own `usage` key, ahead of the message's `usage`.
const TOOL_REPLY: &str = r#"{"id":"msg_2","type":"message","role":"assistant","model":"m","content":[{"type":"tool_use","id":"toolu_1","name":"meter","input":{"usage":{"input_tokens":999,"output_tokens":999},"note":"a \"usage\": {\"input_tokens\": 777} in a string"}}],"stop_reason":"tool_use","stop_sequence":null,"usage":{"input_tokens":12,"output_tokens":34,"cache_read_input_tokens":0}}"#;

const STREAM: &str = concat!(
    "event: message_start\r\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_3\",\"content\":[],\"usage\":{\"input_tokens\":25,\"output_tokens\":1}}}\r\n\r\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"usage output_tokens 5\"}}\n\n",
    "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":40}}\n\n",
    "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
);

/// An upstream that answers each request with the next `(content type, body)`, sent in
/// chunks of `chunk` bytes so the proxy sees the body split at arbitrary places.
async fn chunking_upstream(replies: Vec<(&'static str, &'static str)>, chunk: usize) -> Upstream {
    let replies = Mutex::new(replies.into_iter());
    Upstream::start(move |_| {
        let (content_type, body) = replies.lock().unwrap().next().expect("a scripted reply");
        let (sender, receiver) = mpsc::unbounded_channel();
        for piece in body.as_bytes().chunks(chunk) {
            sender.send(Bytes::copy_from_slice(piece)).unwrap();
        }
        Response::builder()
            .header("content-type", content_type)
            .body(ChannelBody(receiver).boxed())
            .unwrap()
    })
    .await
}

fn keys(line: &serde_json::Value) -> BTreeSet<String> {
    line.as_object().unwrap().keys().cloned().collect()
}

#[tokio::test]
async fn request_log_lines_carry_only_the_summary_and_token_counts() {
    let upstream = chunking_upstream(
        vec![
            ("application/json", TOOL_REPLY),
            ("text/event-stream", STREAM),
            ("application/json", r#"{"input_tokens":17}"#),
        ],
        7,
    )
    .await;
    let proxy = KeyProxy::start("log-lines", &upstream.url, DUMMY_SECRET);

    let json = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await;
    assert_eq!(
        json.body, TOOL_REPLY,
        "a JSON body passes through unchanged"
    );
    let streamed = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await;
    assert_eq!(
        streamed.body, STREAM,
        "an event stream passes through unchanged"
    );
    send(request(
        "POST",
        &proxy.url(COUNT_TOKENS),
        &caller_headers(),
        ASK,
    ))
    .await;
    send(request(
        "GET",
        &proxy.url("/v1/models"),
        &caller_headers(),
        "",
    ))
    .await;

    let lines = proxy.events("request", 4).await;
    let forwarded: BTreeSet<String> = [
        "event",
        "method",
        "path",
        "status",
        "latency_ms",
        "upstream",
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "model",
    ]
    .map(String::from)
    .into();
    for line in &lines[..3] {
        assert_eq!(keys(line), forwarded, "{line}");
        assert_eq!(line["method"], "POST");
        assert_eq!(line["status"], 200);
        assert_eq!(line["upstream"], "test-upstream");
        assert!(line["latency_ms"].is_u64());
    }
    assert_eq!(
        (&lines[0]["input_tokens"], &lines[0]["output_tokens"]),
        (&12.into(), &34.into())
    );
    assert_eq!(
        (&lines[1]["input_tokens"], &lines[1]["output_tokens"]),
        (&25.into(), &40.into())
    );
    assert_eq!(lines[2]["path"], COUNT_TOKENS);
    assert_eq!(lines[2]["input_tokens"], 17);
    assert_eq!(lines[0]["model"], "m", "the JSON message's top-level model");
    assert_eq!(lines[0]["cache_read_input_tokens"], 0);
    assert!(lines[0]["cache_creation_input_tokens"].is_null());
    assert!(
        lines[1]["model"].is_null(),
        "a message_start without a model"
    );
    assert!(lines[2]["model"].is_null(), "count_tokens names no model");

    let refused = &lines[3];
    let summary: BTreeSet<String> = [
        "event",
        "method",
        "path",
        "status",
        "latency_ms",
        "upstream",
    ]
    .map(String::from)
    .into();
    assert_eq!(keys(refused), summary, "{refused}");
    assert_eq!(
        (&refused["method"], &refused["path"], &refused["status"]),
        (&"GET".into(), &"/v1/models".into(), &404.into())
    );
    assert!(refused["upstream"].is_null());
}

#[tokio::test]
async fn upstream_errors_pass_through_unchanged() {
    const OVERLOADED: &str = r#"{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"},"request_id":"req_1"}"#;
    let upstream = Upstream::start(|_| {
        let mut response = json_response(529, OVERLOADED);
        response
            .headers_mut()
            .insert("retry-after", "7".parse().unwrap());
        response
            .headers_mut()
            .insert("request-id", "req_1".parse().unwrap());
        response
    })
    .await;
    let proxy = KeyProxy::start("upstream-errors", &upstream.url, DUMMY_SECRET);

    let answer = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await;

    assert_eq!(answer.status, 529);
    assert_eq!(answer.body, OVERLOADED);
    assert_eq!(answer.headers["retry-after"], "7");
    assert_eq!(answer.headers["request-id"], "req_1");
    let line = &proxy.events("request", 1).await[0];
    assert_eq!(line["status"], 529);
    assert!(line["input_tokens"].is_null());
}

/// An API key, as with a key of one's own.
#[tokio::test]
async fn an_api_key_never_appears_in_any_log_line_or_response() {
    the_credential_never_appears("no-leak-api-key", "x-api-key").await;
}

/// A bearer token, as with a federated token (docs/real-claude.md).
#[tokio::test]
async fn a_bearer_token_never_appears_in_any_log_line_or_response() {
    the_credential_never_appears("no-leak-bearer", "authorization").await;
}

async fn the_credential_never_appears(name: &str, header: &str) {
    const UNAUTHORIZED: &str =
        r#"{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}"#;
    let upstream = chunking_upstream(
        vec![
            ("application/json", TOOL_REPLY),
            ("text/event-stream", STREAM),
            ("application/json", r#"{"input_tokens":17}"#),
            ("application/json", TOOL_REPLY),
        ],
        64,
    )
    .await;
    let rejecting = Upstream::start(|_| json_response(401, UNAUTHORIZED)).await;
    let start = |case: &str, url: &str| {
        KeyProxy::start_with(&format!("{name}-{case}"), DUMMY_SECRET, |dir| {
            config(dir, url, header, true)
        })
    };
    let proxy = start("answered", &upstream.url);
    let rejected = start("rejected", &rejecting.url);
    // Nothing listens on port 9 (discard) on loopback in a test environment.
    let unreachable = start("unreachable", "http://127.0.0.1:9");
    let headers = caller_headers();

    let mut answers: Vec<Answer> = Vec::new();
    for (proxy, method, path) in [
        (&proxy, "POST", MESSAGES),
        (&proxy, "POST", MESSAGES),
        (&proxy, "POST", COUNT_TOKENS),
        (&proxy, "GET", MESSAGES),
        (&proxy, "POST", "/v1/models"),
        (&rejected, "POST", MESSAGES),
        (&unreachable, "POST", MESSAGES),
    ] {
        answers.push(send(request(method, &proxy.url(path), &headers, ASK)).await);
    }
    // A rotation and a broken rotation log too.
    std::fs::write(proxy.dir.join("credential"), "dummy-secret-0001").unwrap();
    answers.push(send(request("POST", &proxy.url(MESSAGES), &headers, ASK)).await);
    std::fs::write(rejected.dir.join("credential"), "").unwrap();
    answers.push(send(request("POST", &rejected.url(MESSAGES), &headers, ASK)).await);

    // The credential was really sent, in this header: there was something to leak.
    let sent = &upstream.received()[0].headers[header];
    assert!(sent.to_str().unwrap().ends_with(DUMMY_SECRET));
    let statuses: Vec<u16> = answers.iter().map(|a| a.status).collect();
    assert_eq!(statuses, [200, 200, 200, 405, 404, 401, 502, 200, 401]);
    let unreachable_body: serde_json::Value = serde_json::from_slice(&answers[6].body).unwrap();
    assert_eq!(unreachable_body["error"]["type"], "api_error");
    for answer in &answers {
        let everything = answer.everything();
        for secret in [DUMMY_SECRET, "dummy-secret-0001", CALLER_SECRET] {
            assert!(
                !everything.contains(secret),
                "a response shows {secret}: {everything}"
            );
        }
    }
    proxy.events("request", 6).await;
    proxy.events("credential_reloaded", 1).await;
    rejected.events("credential_reload_failed", 1).await;
    unreachable.events("request", 1).await;
    for (name, proxy) in [
        ("proxy", &proxy),
        ("rejected", &rejected),
        ("unreachable", &unreachable),
    ] {
        let logs = proxy.logs();
        assert!(!logs.is_empty());
        for line in logs {
            for secret in [DUMMY_SECRET, "dummy-secret-0001", CALLER_SECRET] {
                assert!(!line.contains(secret), "{name} logged {secret}: {line}");
            }
            serde_json::from_str::<serde_json::Value>(&line)
                .unwrap_or_else(|_| panic!("{name} wrote a line that is not JSON: {line}"));
        }
    }
}

/// A stream as the Messages API sends it with prompt caching: `message_start` names the
/// model and carries the cache counts, `message_delta` the final output count.
const CACHED_STREAM: &str = concat!(
    "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_4\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"claude-haiku-5-5\",\"content\":[],\"usage\":{\"input_tokens\":3,\"cache_creation_input_tokens\":1200,\"cache_read_input_tokens\":18000,\"output_tokens\":1}}}\n\n",
    "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_2\",\"name\":\"edit\",\"input\":{}}}\n\n",
    "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"model\\\": \\\"claude-opus-9\\\"}\"}}\n\n",
    "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"},\"usage\":{\"output_tokens\":57}}\n\n",
    "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
);

/// A JSON message whose content names other models (a tool's input, a string) before
/// the message's own top-level `model`.
const JSON_WITH_MODELS_IN_CONTENT: &str = r#"{"id":"msg_5","type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_3","name":"pick","input":{"model":"claude-opus-9"}},{"type":"text","text":"\"model\": \"x\""}],"model":"claude-sonnet-5-5","stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":9,"cache_creation_input_tokens":5,"cache_read_input_tokens":7,"output_tokens":2}}"#;

/// A model name longer than any real one is not logged (the scanner keeps no long values).
const JSON_WITH_A_HUGE_MODEL: &str = concat!(
    r#"{"id":"msg_6","type":"message","role":"assistant","model":""#,
    "mmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmm",
    r#"","content":[],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":1,"output_tokens":1}}"#,
);

#[tokio::test]
async fn request_log_lines_name_the_model_and_the_cache_token_counts() {
    let upstream = chunking_upstream(
        vec![
            ("text/event-stream", CACHED_STREAM),
            ("application/json", JSON_WITH_MODELS_IN_CONTENT),
            ("application/json", JSON_WITH_A_HUGE_MODEL),
        ],
        5,
    )
    .await;
    let proxy = KeyProxy::start("log-models", &upstream.url, DUMMY_SECRET);
    for _ in 0..3 {
        let answer = send(request(
            "POST",
            &proxy.url(MESSAGES),
            &caller_headers(),
            ASK,
        ))
        .await;
        assert_eq!(answer.status, 200);
    }

    let lines = proxy.events("request", 3).await;
    let counts = |line: &serde_json::Value| {
        [
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        ]
        .map(|key| line[key].as_u64())
    };
    assert_eq!(lines[0]["model"], "claude-haiku-5-5");
    assert_eq!(
        counts(&lines[0]),
        [Some(3), Some(1200), Some(18000), Some(57)]
    );
    assert_eq!(
        lines[1]["model"], "claude-sonnet-5-5",
        "the top-level model, not one inside the content"
    );
    assert_eq!(counts(&lines[1]), [Some(9), Some(5), Some(7), Some(2)]);
    assert!(lines[2]["model"].is_null(), "{}", lines[2]);
    assert_eq!(lines[2]["input_tokens"], 1);
}
