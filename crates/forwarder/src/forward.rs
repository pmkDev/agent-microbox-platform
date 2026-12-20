//! The forwarding: refuses everything but the Messages API, replaces the agent's
//! authentication with the run's identity, and passes the PII service's answer back as it
//! arrives.

use std::sync::Arc;
use std::time::Instant;

use amp_hop::credential::CredentialFile;
use amp_hop::messages::{
    self, HopBody, HopClient, Route, copy_request_headers, refuse, refuse_route,
    strip_response_headers,
};
use amp_hop::request::{Observed, Summary};
use amp_hop::serve::Hop;
use http_body_util::BodyExt;
use hyper::body::Incoming;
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

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let summary = Summary {
            method: parts.method.clone(),
            path: parts.uri.path().to_owned(),
            upstream: "pii-service".to_owned(),
            started,
            fields: vec![("run_id", self.run_id().into())],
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
            summary.log(response.status(), &());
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
                let body = Observed::new(body, (), parts.status, summary);
                Response::from_parts(parts, body.boxed())
            }
            Err(_) => {
                let response = refuse(
                    StatusCode::BAD_GATEWAY,
                    "api_error",
                    "the PII service is unreachable",
                );
                summary.log(response.status(), &());
                response
            }
        }
    }
}

impl Hop for Forwarder {
    async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<HopBody> {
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
}
