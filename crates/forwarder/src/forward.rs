//! The forwarding: refuses everything but the Messages API, replaces the agent's
//! authentication with the run's identity, and passes the PII service's answer back as it
//! arrives.

use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Instant;

use amp_hop::credential::CredentialFile;
use amp_hop::log;
use amp_hop::messages::{
    self, HopBody, HopClient, Route, copy_request_headers, elapsed_ms, refuse, refuse_route,
    strip_response_headers,
};
use http_body_util::BodyExt;
use hyper::body::{Body, Bytes, Frame, Incoming, SizeHint};
use hyper::header::{HeaderName, HeaderValue};
use hyper::{Method, Request, Response, StatusCode, Uri};

/// The header that names the run to the PII service.
const RUN_ID: HeaderName = HeaderName::from_static("x-run-id");

pub struct Forwarder {
    pii_service: String,
    run_id: HeaderValue,
    token: CredentialFile,
    client: HopClient,
}

impl Forwarder {
    /// `run_id` has been validated, so it is a valid header value.
    pub fn new(
        pii_service: String,
        run_id: HeaderValue,
        token: CredentialFile,
        client: HopClient,
    ) -> Self {
        Self {
            pii_service,
            run_id,
            token,
            client,
        }
    }

    pub fn run_id(&self) -> &str {
        // Built from a validated run id, which is visible ASCII.
        self.run_id.to_str().unwrap_or_default()
    }

    pub async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<HopBody> {
        let started = Instant::now();
        let method = request.method().clone();
        let path = request.uri().path().to_owned();
        // count_tokens is forwarded; whether the upstream supports it is the key proxy's
        // decision.
        match messages::route(&method, &path, true) {
            Route::Forward => self.forward(request, started).await,
            refused => refuse_route(
                &refused,
                &method,
                &path,
                started,
                [("run_id", self.run_id().into())],
            ),
        }
    }

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let summary = Summary {
            method: parts.method.clone(),
            path: parts.uri.path().to_owned(),
            run_id: self.run_id().to_owned(),
            started,
        };
        let path_and_query = parts
            .uri
            .path_and_query()
            .map_or(summary.path.as_str(), |pq| pq.as_str());
        let Ok(uri) = format!("{}{path_and_query}", self.pii_service).parse::<Uri>() else {
            let response = refuse(
                StatusCode::BAD_REQUEST,
                "invalid_request_error",
                "invalid request target",
            );
            summary.log(response.status());
            return response;
        };
        let mut outgoing = Request::new(body);
        *outgoing.method_mut() = Method::POST;
        *outgoing.uri_mut() = uri;
        let headers = outgoing.headers_mut();
        copy_request_headers(&parts.headers, headers);
        let (name, value) = self.token.header();
        headers.insert(name, value);
        headers.insert(RUN_ID, self.run_id.clone());

        match self.client.request(outgoing).await {
            Ok(response) => {
                let (mut parts, body) = response.into_parts();
                strip_response_headers(&mut parts.headers);
                let body = Logged {
                    inner: body,
                    status: parts.status,
                    summary: Some(summary),
                };
                Response::from_parts(parts, body.boxed())
            }
            Err(_) => {
                let response = refuse(
                    StatusCode::BAD_GATEWAY,
                    "api_error",
                    "the PII service is unreachable",
                );
                summary.log(response.status());
                response
            }
        }
    }
}

/// What one forwarded request's log line says.
struct Summary {
    method: Method,
    path: String,
    run_id: String,
    started: Instant,
}

impl Summary {
    fn log(&self, status: StatusCode) {
        log::event(
            "request",
            [
                ("method", self.method.as_str().into()),
                ("path", self.path.as_str().into()),
                ("status", status.as_u16().into()),
                ("latency_ms", elapsed_ms(self.started).into()),
                ("upstream", "pii-service".into()),
                ("run_id", self.run_id.as_str().into()),
            ],
        );
    }
}

/// The PII service's response body, passed through frame by frame as it arrives. It
/// writes the request's log line when it ends or the agent goes away.
struct Logged {
    inner: Incoming,
    status: StatusCode,
    summary: Option<Summary>,
}

impl Body for Logged {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, hyper::Error>>> {
        Pin::new(&mut self.get_mut().inner).poll_frame(cx)
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

impl Drop for Logged {
    fn drop(&mut self) {
        if let Some(summary) = self.summary.take() {
            summary.log(self.status);
        }
    }
}
