//! The proxy: refuses everything but the Messages API, swaps the caller's authentication
//! for the proxy's credential, and passes the upstream's answer back as it arrives.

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
use hyper::header;
use hyper::{Method, Request, Response, StatusCode, Uri};

use crate::config::Upstream;
use crate::usage::Usage;

pub struct Proxy {
    upstream: Upstream,
    /// None when the upstream needs no credential: the request then carries none at all.
    credential: Option<CredentialFile>,
    client: HopClient,
}

impl Proxy {
    pub fn new(upstream: Upstream, credential: Option<CredentialFile>, client: HopClient) -> Self {
        Self {
            upstream,
            credential,
            client,
        }
    }

    pub async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<HopBody> {
        let started = Instant::now();
        let method = request.method().clone();
        let path = request.uri().path().to_owned();
        match messages::route(&method, &path, self.upstream.count_tokens) {
            Route::Forward => self.forward(request, started).await,
            refused => refuse_route(&refused, &method, &path, started, []),
        }
    }

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<HopBody> {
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
        copy_request_headers(&parts.headers, headers);
        if let Some(credential) = &self.credential {
            let (name, value) = credential.header();
            headers.insert(name, value);
        }

        match self.client.request(upstream_request).await {
            Ok(response) => {
                let (mut parts, body) = response.into_parts();
                strip_response_headers(&mut parts.headers);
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
