//! The forwarder replaces whatever the agent sends to authenticate or to name itself with
//! the run's identity: the configured run id and the pod's service-account token.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{
    AGENT_SECRET, ASK, Forwarder, MESSAGES, PiiService, RUN_ID, SA_TOKEN, agent_headers, request,
};

#[tokio::test]
async fn the_agents_credential_never_passes() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("agent-credential", &pii.url);

    let answer = forwarder
        .send(request("POST", MESSAGES, &agent_headers(), ASK))
        .await;

    assert_eq!(answer.status, 200);
    let received = pii.received();
    assert_eq!(received.len(), 1);
    let headers = &received[0].headers;
    for (name, value) in headers {
        let value = String::from_utf8_lossy(value.as_bytes());
        assert!(
            !value.contains(AGENT_SECRET),
            "the agent's credential reached the PII service in {name}"
        );
    }
    for name in [
        "x-api-key",
        "proxy-authorization",
        "cookie",
        "x-goog-api-key",
        "x-amp-session",
        "x-amp-visitor",
    ] {
        assert!(
            !headers.contains_key(name),
            "{name} reached the PII service"
        );
    }
    let authorization: Vec<_> = headers.get_all("authorization").iter().collect();
    assert_eq!(
        authorization,
        [format!("Bearer {SA_TOKEN}").as_str()],
        "the PII service must see exactly the pod's service-account token"
    );
    let run_ids: Vec<_> = headers.get_all("x-run-id").iter().collect();
    assert_eq!(run_ids, [RUN_ID], "the agent cannot name its own run");
    assert_eq!(headers["anthropic-version"], "2023-06-01");
    assert_eq!(headers["anthropic-beta"], "tools-2024-04-04");
    assert_eq!(headers["user-agent"], "claude-cli/test");
    assert_eq!(headers["content-type"], "application/json");
    assert_eq!(received[0].method, "POST");
    assert_eq!(received[0].path_and_query, MESSAGES);
    assert_eq!(received[0].body, ASK, "the body is forwarded unchanged");
}
