//! Which requests a hop forwards, and how it answers the rest itself.

#![allow(clippy::unwrap_used, clippy::expect_used)]

use std::time::Instant;

use amp_hop::messages::{COUNT_TOKENS, MESSAGES, Refusal, Route, route};
use hyper::{Method, StatusCode, header};

fn refusal(method: &Method, path: &str, count_tokens: bool) -> Option<Refusal> {
    match route(method, path, count_tokens) {
        Route::Forward => None,
        Route::Refuse(refusal) => Some(refusal),
    }
}

#[test]
fn only_post_to_a_messages_api_path_is_forwarded() {
    assert!(matches!(
        route(&Method::POST, MESSAGES, false),
        Route::Forward
    ));
    assert!(matches!(
        route(&Method::POST, COUNT_TOKENS, true),
        Route::Forward
    ));

    for (method, path, count_tokens, expected) in [
        (Method::GET, MESSAGES, true, Refusal::WrongMethod),
        (Method::PUT, COUNT_TOKENS, true, Refusal::WrongMethod),
        (Method::POST, COUNT_TOKENS, false, Refusal::NotFound),
        (Method::POST, "/v1/complete", true, Refusal::NotFound),
        (Method::GET, "/", true, Refusal::NotFound),
    ] {
        assert_eq!(
            refusal(&method, path, count_tokens),
            Some(expected),
            "{method} {path}"
        );
    }
}

#[test]
fn a_refusal_is_answered_as_a_messages_api_error() {
    let wrong_method = Refusal::WrongMethod.answer(&Method::GET, MESSAGES, Instant::now(), []);
    assert_eq!(wrong_method.status(), StatusCode::METHOD_NOT_ALLOWED);
    assert_eq!(wrong_method.headers()[header::ALLOW], "POST");

    let not_found = Refusal::NotFound.answer(&Method::POST, "/v1/complete", Instant::now(), []);
    assert_eq!(not_found.status(), StatusCode::NOT_FOUND);
    assert_eq!(
        not_found.headers()[header::CONTENT_TYPE],
        "application/json"
    );

    let killed = Refusal::KillSwitch.answer(&Method::POST, MESSAGES, Instant::now(), []);
    assert_eq!(killed.status(), StatusCode::SERVICE_UNAVAILABLE);
}
