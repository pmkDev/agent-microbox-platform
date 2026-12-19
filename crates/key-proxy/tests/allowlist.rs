//! The key proxy is not a general proxy: only the Messages API reaches the upstream.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{
    ASK, COUNT_TOKENS, DUMMY_SECRET, KeyProxy, MESSAGES, Upstream, caller_headers, config, request,
    send,
};

#[tokio::test]
async fn non_allowlisted_paths_and_methods_are_refused_and_never_forwarded() {
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start("allowlist", &upstream.url, DUMMY_SECRET);
    let headers = caller_headers();

    let refused = [
        ("POST", "/v1/complete", 404),
        ("POST", "/v1/models", 404),
        ("GET", "/v1/models", 404),
        ("POST", "/v1/messages/batches", 404),
        ("POST", "/v1/messages/", 404),
        ("POST", "/v1/messages/../models", 404),
        ("POST", "/V1/MESSAGES", 404),
        ("POST", "/", 404),
        ("POST", "/v1/files", 404),
        ("GET", MESSAGES, 405),
        ("PUT", MESSAGES, 405),
        ("DELETE", MESSAGES, 405),
        ("PATCH", MESSAGES, 405),
        ("OPTIONS", MESSAGES, 405),
        ("GET", COUNT_TOKENS, 405),
    ];
    for (method, path, status) in refused {
        let answer = send(request(method, &proxy.url(path), &headers, ASK)).await;
        assert_eq!(answer.status, status, "{method} {path}");
        let body: serde_json::Value = serde_json::from_slice(&answer.body).unwrap();
        assert_eq!(body["type"], "error", "{method} {path}: {body}");
    }
    let absolute_form = request(
        "POST",
        &format!("http://{}/v1/models", proxy.addr),
        &headers,
        ASK,
    );
    assert_eq!(send(absolute_form).await.status, 404);

    assert!(
        upstream.received().is_empty(),
        "refused requests reached the upstream: {:?}",
        upstream.received()
    );

    // The allowlisted paths still pass, query string included (Claude Code sends `?beta=true`).
    let allowed = send(request(
        "POST",
        &proxy.url("/v1/messages?beta=true"),
        &headers,
        ASK,
    ))
    .await;
    assert_eq!(allowed.status, 200);
    let counted = send(request("POST", &proxy.url(COUNT_TOKENS), &headers, ASK)).await;
    assert_eq!(counted.status, 200);
    let paths: Vec<String> = upstream
        .received()
        .into_iter()
        .map(|r| r.path_and_query)
        .collect();
    assert_eq!(paths, ["/v1/messages?beta=true", COUNT_TOKENS]);
    assert!(upstream.received().iter().all(|r| r.method == "POST"));
}

#[tokio::test]
async fn count_tokens_is_refused_when_the_upstream_does_not_support_it() {
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start_with("no-count-tokens", DUMMY_SECRET, |dir| {
        config(dir, &upstream.url, "x-api-key", false)
    });

    let answer = send(request(
        "POST",
        &proxy.url(COUNT_TOKENS),
        &caller_headers(),
        ASK,
    ))
    .await;

    assert_eq!(answer.status, 404);
    assert!(upstream.received().is_empty());
}
