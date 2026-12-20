//! The key proxy is the only holder of the model credential: callers' credentials never
//! reach the upstream, only the proxy's own does, and it never shows up anywhere else.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{
    ASK, CALLER_SECRET, DUMMY_SECRET, KeyProxy, MESSAGES, Upstream, caller_headers, config,
    request, send,
};

#[tokio::test]
async fn incoming_credentials_never_reach_the_upstream() {
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start("incoming-credentials", &upstream.url, DUMMY_SECRET);

    let answer = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await;

    assert_eq!(answer.status, 200);
    let received = upstream.received();
    assert_eq!(received.len(), 1);
    let headers = &received[0].headers;
    for (name, value) in headers {
        let value = String::from_utf8_lossy(value.as_bytes());
        assert!(
            !value.contains(CALLER_SECRET),
            "the caller's credential reached the upstream in {name}"
        );
    }
    for name in [
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-goog-api-key",
    ] {
        assert!(!headers.contains_key(name), "{name} reached the upstream");
    }
    let api_keys: Vec<_> = headers.get_all("x-api-key").iter().collect();
    assert_eq!(
        api_keys,
        [DUMMY_SECRET],
        "the upstream must see exactly the proxy's credential"
    );
    assert_eq!(
        received[0].body, ASK,
        "the request body is forwarded unchanged"
    );
    assert_eq!(headers["anthropic-version"], "2023-06-01");
}

#[tokio::test]
async fn a_bearer_credential_replaces_the_callers_authorization() {
    let upstream = Upstream::replying().await;
    let proxy = KeyProxy::start_with("bearer-credential", DUMMY_SECRET, |dir| {
        config(dir, &upstream.url, "authorization", true)
    });

    let answer = send(request(
        "POST",
        &proxy.url(MESSAGES),
        &caller_headers(),
        ASK,
    ))
    .await;

    assert_eq!(answer.status, 200);
    let received = upstream.received();
    let headers = &received[0].headers;
    let authorization: Vec<_> = headers.get_all("authorization").iter().collect();
    assert_eq!(authorization, ["Bearer dummy-secret-0000"]);
    assert!(
        !headers.contains_key("x-api-key"),
        "x-api-key reached the upstream"
    );
}
