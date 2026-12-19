//! The forwarder passes only the Messages API paths the key proxy accepts. Anything else
//! is answered by the forwarder itself and never reaches the PII service.

#![allow(clippy::unwrap_used, clippy::expect_used)]

mod support;

use support::{ASK, COUNT_TOKENS, Forwarder, MESSAGES, PiiService, agent_headers, request};

#[tokio::test]
async fn unknown_paths_are_refused_and_not_forwarded() {
    let pii = PiiService::replying().await;
    let forwarder = Forwarder::start("unknown-paths", &pii.url);

    for path in [
        "/v1/models",
        "/v1/complete",
        "/v1/messages/batches",
        "/v1/messages/",
        "/v1/messages/count_tokens/x",
        "/V1/MESSAGES",
        "/",
        "/v1/../v1/models",
    ] {
        let answer = forwarder
            .send(request("POST", path, &agent_headers(), ASK))
            .await;
        assert_eq!(answer.status, 404, "{path}");
        let body: serde_json::Value = serde_json::from_slice(&answer.body).unwrap();
        assert_eq!(body["type"], "error", "{path}");
        assert_eq!(body["error"]["type"], "not_found_error", "{path}");
    }
    for path in [MESSAGES, COUNT_TOKENS] {
        for method in ["GET", "PUT", "DELETE"] {
            let answer = forwarder
                .send(request(method, path, &agent_headers(), ASK))
                .await;
            assert_eq!(answer.status, 405, "{method} {path}");
            assert_eq!(answer.headers["allow"], "POST");
        }
    }

    assert!(
        pii.received().is_empty(),
        "a refused request reached the PII service"
    );
    let refused = forwarder.events("request", 14).await;
    assert!(refused.iter().all(|line| line["upstream"].is_null()));
    assert!(refused.iter().all(|line| line["run_id"] == "run-0001"));
}
