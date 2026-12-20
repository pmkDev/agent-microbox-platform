//! The proxy: refuses everything but the Messages API, swaps the caller's authentication
//! for the proxy's credential, and passes the upstream's answer back as it arrives.

use std::sync::Arc;
use std::time::Instant;

use amp_hop::credential::CredentialFile;
use amp_hop::messages::{
    self, HopBody, HopClient, Route, copy_request_headers, refuse, refuse_route,
    strip_response_headers,
};
use amp_hop::request::{Observe, Observed, Summary};
use amp_hop::serve::Hop;
use http_body_util::BodyExt;
use hyper::body::Incoming;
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

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let path = parts.uri.path().to_owned();
        let summary = Summary {
            method: parts.method.clone(),
            path: path.clone(),
            upstream: self.upstream.name.clone(),
            started,
            fields: Vec::new(),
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
            summary.log(response.status(), &Usage::None);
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
                let body = Observed::new(body, usage, parts.status, summary);
                Response::from_parts(parts, body.boxed())
            }
            Err(_) => {
                let response = refuse(
                    StatusCode::BAD_GATEWAY,
                    "api_error",
                    "the upstream is unreachable",
                );
                summary.log(response.status(), &Usage::None);
                response
            }
        }
    }
}

impl Hop for Proxy {
    async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<HopBody> {
        let started = Instant::now();
        let method = request.method().clone();
        let path = request.uri().path().to_owned();
        match messages::route(&method, &path, self.upstream.count_tokens) {
            Route::Forward => self.forward(request, started).await,
            refused => refuse_route(&refused, &method, &path, started, []),
        }
    }
}

/// The token counts go into the request's log line, `null` when the response did not
/// report them.
impl Observe for Usage {
    fn feed(&mut self, data: &[u8]) {
        Usage::feed(self, data);
    }

    fn fields(&self) -> Vec<(&'static str, serde_json::Value)> {
        let counts = self.counts();
        vec![
            ("input_tokens", counts.input_tokens.into()),
            ("output_tokens", counts.output_tokens.into()),
        ]
    }
}
