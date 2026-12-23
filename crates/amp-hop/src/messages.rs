//! The Messages API as a hop sees it: which requests it forwards, which headers pass in
//! each direction, and how it answers on its own.

use std::time::{Duration, Instant};

use http_body_util::combinators::BoxBody;
use http_body_util::{BodyExt, Full};
use hyper::body::{Body, Bytes, Incoming};
use hyper::header::{self, HeaderMap, HeaderName, HeaderValue};
use hyper::{Method, Response, StatusCode};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::TokioExecutor;
use serde_json::{Value, json};

use crate::log;

pub const MESSAGES: &str = "/v1/messages";
pub const COUNT_TOKENS: &str = "/v1/messages/count_tokens";

/// The only request headers a hop passes on. Everything else, every credential header in
/// particular (`authorization`, `x-api-key`, `proxy-authorization`, `cookie`, and any
/// vendor's own), is dropped.
const FORWARDED_REQUEST_HEADERS: [HeaderName; 5] = [
    header::CONTENT_TYPE,
    header::ACCEPT,
    header::USER_AGENT,
    HeaderName::from_static("anthropic-version"),
    HeaderName::from_static("anthropic-beta"),
];

/// Response headers that belong to one connection, plus cookies, which are not passed back.
const DROPPED_RESPONSE_HEADERS: [HeaderName; 8] = [
    header::CONNECTION,
    header::TRANSFER_ENCODING,
    header::UPGRADE,
    header::TE,
    header::TRAILER,
    header::PROXY_AUTHENTICATE,
    header::SET_COOKIE,
    HeaderName::from_static("keep-alive"),
];

/// The longest refused path written to a log line.
const MAX_LOGGED_PATH: usize = 256;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

pub type HopBody = BoxBody<Bytes, hyper::Error>;
pub type HopClient<B = Incoming> = Client<HttpsConnector<HttpConnector>, B>;

/// Builds the client a hop forwards with: HTTP/1.1, plain or TLS (rustls with the system's
/// roots).
pub fn client<B>() -> std::io::Result<HopClient<B>>
where
    B: Body + Send,
    B::Data: Send,
{
    let mut http = HttpConnector::new();
    http.enforce_http(false);
    http.set_connect_timeout(Some(CONNECT_TIMEOUT));
    let https = HttpsConnectorBuilder::new()
        .with_provider_and_native_roots(rustls::crypto::aws_lc_rs::default_provider())?
        .https_or_http()
        .enable_http1()
        .wrap_connector(http);
    Ok(Client::builder(TokioExecutor::new()).build(https))
}

/// What a hop does with a request.
pub enum Route {
    Forward,
    /// Answered by the hop itself, never forwarded.
    Refuse(Refusal),
}

/// Why a hop answers a request itself instead of forwarding it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Refusal {
    /// A Messages API path, but not `POST`: `405 invalid_request_error`.
    WrongMethod,
    /// Not a Messages API path: `404 not_found_error`.
    NotFound,
    /// The kill switch is active (`amp kill`): `503 api_error`, whatever the request.
    KillSwitch,
}

/// `POST /v1/messages`, and `POST /v1/messages/count_tokens` if `count_tokens`, are
/// forwarded; nothing else is.
pub fn route(method: &Method, path: &str, count_tokens: bool) -> Route {
    let known = path == MESSAGES || (path == COUNT_TOKENS && count_tokens);
    match (known, method == Method::POST) {
        (true, true) => Route::Forward,
        (true, false) => Route::Refuse(Refusal::WrongMethod),
        (false, _) => Route::Refuse(Refusal::NotFound),
    }
}

impl Refusal {
    /// The answer to a request that is not forwarded, logged as a `request` line with
    /// `upstream: null`, the hop's `extra` fields after it.
    pub fn answer(
        self,
        method: &Method,
        path: &str,
        started: Instant,
        extra: impl IntoIterator<Item = (&'static str, Value)>,
    ) -> Response<HopBody> {
        let response = match self {
            Self::WrongMethod => {
                let mut response = refuse(
                    StatusCode::METHOD_NOT_ALLOWED,
                    "invalid_request_error",
                    "only POST is allowed",
                );
                response
                    .headers_mut()
                    .insert(header::ALLOW, HeaderValue::from_static("POST"));
                response
            }
            Self::NotFound => refuse(
                StatusCode::NOT_FOUND,
                "not_found_error",
                "not a Messages API path",
            ),
            Self::KillSwitch => refuse(
                StatusCode::SERVICE_UNAVAILABLE,
                "api_error",
                "the platform's kill switch is active (amp kill): no model call is forwarded \
                 until it is released (amp kill --release)",
            ),
        };
        let mut end = path.len().min(MAX_LOGGED_PATH);
        while !path.is_char_boundary(end) {
            end -= 1;
        }
        let fields: Vec<(&'static str, Value)> = [
            ("method", method.as_str().into()),
            ("path", path[..end].into()),
            ("status", response.status().as_u16().into()),
            ("latency_ms", elapsed_ms(started).into()),
            ("upstream", Value::Null),
        ]
        .into_iter()
        .chain(extra)
        .collect();
        log::event("request", fields);
        response
    }
}

/// Copies the headers a hop passes on from `from` to `to`.
pub fn copy_request_headers(from: &HeaderMap, to: &mut HeaderMap) {
    for name in FORWARDED_REQUEST_HEADERS {
        for value in from.get_all(&name) {
            to.append(name.clone(), value.clone());
        }
    }
}

/// Removes the response headers a hop does not pass back.
pub fn strip_response_headers(headers: &mut HeaderMap) {
    for name in DROPPED_RESPONSE_HEADERS {
        headers.remove(name);
    }
}

/// A Messages API error answered by the hop itself.
pub fn refuse(status: StatusCode, kind: &str, message: &str) -> Response<HopBody> {
    let body = json!({"type": "error", "error": {"type": kind, "message": message}});
    let mut response = Response::new(
        Full::new(Bytes::from(body.to_string()))
            .map_err(|never| match never {})
            .boxed(),
    );
    *response.status_mut() = status;
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    response
}

/// Milliseconds since `started`, for a log line.
pub fn elapsed_ms(started: Instant) -> u64 {
    u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX)
}
