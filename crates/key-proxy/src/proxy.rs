//! The proxy: refuses everything but the Messages API, swaps the caller's authentication
//! for the proxy's credential, and passes the upstream's answer back as it arrives.

use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use http_body_util::combinators::BoxBody;
use http_body_util::{BodyExt, Full};
use hyper::body::{Body, Bytes, Frame, Incoming, SizeHint};
use hyper::header::{self, HeaderMap, HeaderName, HeaderValue};
use hyper::{Method, Request, Response, StatusCode, Uri};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::TokioExecutor;
use serde_json::{Value, json};

use crate::config::Upstream;
use crate::credential::CredentialFile;
use crate::log;
use crate::usage::Usage;

pub const MESSAGES: &str = "/v1/messages";
pub const COUNT_TOKENS: &str = "/v1/messages/count_tokens";

/// The only request headers passed upstream. Everything else, every credential header
/// in particular (`authorization`, `x-api-key`, `proxy-authorization`, `cookie`, and any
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

pub type ProxyBody = BoxBody<Bytes, hyper::Error>;

/// Builds the upstream client: HTTP/1.1, plain or TLS (rustls with the system's roots).
pub fn upstream_client() -> std::io::Result<Client<HttpsConnector<HttpConnector>, Incoming>> {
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

pub struct Proxy {
    upstream: Upstream,
    credential: CredentialFile,
    client: Client<HttpsConnector<HttpConnector>, Incoming>,
}

enum Route {
    Forward,
    WrongMethod,
    NotFound,
}

impl Proxy {
    pub fn new(
        upstream: Upstream,
        credential: CredentialFile,
        client: Client<HttpsConnector<HttpConnector>, Incoming>,
    ) -> Self {
        Self {
            upstream,
            credential,
            client,
        }
    }

    fn route(&self, method: &Method, path: &str) -> Route {
        let known = path == MESSAGES || (path == COUNT_TOKENS && self.upstream.count_tokens);
        match (known, method == Method::POST) {
            (true, true) => Route::Forward,
            (true, false) => Route::WrongMethod,
            (false, _) => Route::NotFound,
        }
    }

    pub async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<ProxyBody> {
        let started = Instant::now();
        let method = request.method().clone();
        let path = request.uri().path().to_owned();
        match self.route(&method, &path) {
            Route::Forward => self.forward(request, started).await,
            Route::WrongMethod => {
                let mut response = refuse(
                    StatusCode::METHOD_NOT_ALLOWED,
                    "invalid_request_error",
                    "only POST is allowed",
                );
                response
                    .headers_mut()
                    .insert(header::ALLOW, HeaderValue::from_static("POST"));
                log_refused(&method, &path, &response, started);
                response
            }
            Route::NotFound => {
                let response = refuse(
                    StatusCode::NOT_FOUND,
                    "not_found_error",
                    "not a Messages API path",
                );
                log_refused(&method, &path, &response, started);
                response
            }
        }
    }

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<ProxyBody> {
        let (parts, body) = request.into_parts();
        let path = parts.uri.path().to_owned();
        let summary = Summary {
            method: parts.method.to_string(),
            path: path.clone(),
            upstream: self.upstream.name.clone(),
            started,
        };
        let path_and_query = parts
            .uri
            .path_and_query()
            .map_or(path.as_str(), |pq| pq.as_str());
        let Ok(uri) = format!("{}{path_and_query}", self.upstream.base).parse::<Uri>() else {
            let response = refuse(
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid request target",
            );
            summary.log(response.status(), Usage::None.counts());
            return response;
        };
        let mut upstream_request = Request::new(body);
        *upstream_request.method_mut() = Method::POST;
        *upstream_request.uri_mut() = uri;
        let headers = upstream_request.headers_mut();
        for name in FORWARDED_REQUEST_HEADERS {
            for value in parts.headers.get_all(&name) {
                headers.append(name.clone(), value.clone());
            }
        }
        let (name, value) = self.credential.header();
        headers.insert(name, value);

        match self.client.request(upstream_request).await {
            Ok(response) => {
                let (mut parts, body) = response.into_parts();
                strip(&mut parts.headers);
                let content_type = parts
                    .headers
                    .get(header::CONTENT_TYPE)
                    .and_then(|value| value.to_str().ok())
                    .unwrap_or_default();
                let usage = Usage::for_response(&summary.path, parts.status.as_u16(), content_type);
                let body = Observed {
                    inner: body,
                    usage,
                    status: parts.status,
                    summary: Some(summary),
                };
                Response::from_parts(parts, body.boxed())
            }
            Err(_) => {
                let response = refuse(
                    StatusCode::BAD_GATEWAY,
                    "api_error",
                    "the upstream is unreachable",
                );
                summary.log(response.status(), Usage::None.counts());
                response
            }
        }
    }
}

fn strip(headers: &mut HeaderMap) {
    for name in DROPPED_RESPONSE_HEADERS {
        headers.remove(name);
    }
}

/// A Messages API error answered by the proxy itself.
fn refuse(status: StatusCode, kind: &str, message: &str) -> Response<ProxyBody> {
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

fn log_refused(method: &Method, path: &str, response: &Response<ProxyBody>, started: Instant) {
    let mut end = path.len().min(MAX_LOGGED_PATH);
    while !path.is_char_boundary(end) {
        end -= 1;
    }
    log::event(
        "request",
        [
            ("method", method.as_str().into()),
            ("path", path[..end].into()),
            ("status", response.status().as_u16().into()),
            ("latency_ms", elapsed_ms(started).into()),
            ("upstream", Value::Null),
        ],
    );
}

fn elapsed_ms(started: Instant) -> u64 {
    u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX)
}

/// What one forwarded request's log line says.
struct Summary {
    method: String,
    path: String,
    upstream: String,
    started: Instant,
}

impl Summary {
    fn log(&self, status: StatusCode, counts: crate::usage::Counts) {
        log::event(
            "request",
            [
                ("method", self.method.as_str().into()),
                ("path", self.path.as_str().into()),
                ("status", status.as_u16().into()),
                ("latency_ms", elapsed_ms(self.started).into()),
                ("upstream", self.upstream.as_str().into()),
                ("input_tokens", counts.input_tokens.into()),
                ("output_tokens", counts.output_tokens.into()),
            ],
        );
    }
}

/// The upstream's response body, passed through frame by frame as it arrives. It reads
/// token counts on the way and writes the request's log line when it ends or the caller
/// goes away.
struct Observed {
    inner: Incoming,
    usage: Usage,
    status: StatusCode,
    summary: Option<Summary>,
}

impl Body for Observed {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, hyper::Error>>> {
        let this = self.get_mut();
        let frame = Pin::new(&mut this.inner).poll_frame(cx);
        if let Poll::Ready(Some(Ok(frame))) = &frame
            && let Some(data) = frame.data_ref()
        {
            this.usage.feed(data);
        }
        frame
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

impl Drop for Observed {
    fn drop(&mut self) {
        if let Some(summary) = self.summary.take() {
            summary.log(self.status, self.usage.counts());
        }
    }
}
