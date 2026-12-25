//! The forwarding: refuses everything but the Messages API, replaces the agent's
//! authentication with the run's identity, and passes the PII service's answer back as it
//! arrives.

use std::sync::Arc;
use std::time::Instant;

use amp_hop::credential::CredentialFile;
use amp_hop::messages::{
    self, HopBody, HopClient, Route, copy_request_headers, refuse, strip_response_headers,
};
use amp_hop::request::{Observed, Summary};
use amp_hop::serve::Hop;
use http_body_util::BodyExt;
use hyper::body::Incoming;
use hyper::header::{HeaderName, HeaderValue};
use hyper::{Method, Request, Response, StatusCode, Uri};

use crate::recorder::ProcessRecorder;

/// The header that names the run to the PII service.
const RUN_ID: HeaderName = HeaderName::from_static("x-run-id");
/// The PII service's count of PII values it detected in the request. It is logged as
/// `pii_detections` (the run's PII detection rate is computed from these lines) and
/// removed: it is the run's record, not the agent's.
const PII_DETECTIONS: HeaderName = HeaderName::from_static("x-amp-pii-detections");

pub struct Forwarder {
    pii_service: String,
    run_id: HeaderValue,
    token: CredentialFile,
    client: HopClient,
    recorder: Arc<ProcessRecorder>,
}

impl Forwarder {
    /// `run_id` has been validated, so it is a valid header value.
    pub fn new(
        pii_service: String,
        run_id: HeaderValue,
        token: CredentialFile,
        client: HopClient,
        recorder: ProcessRecorder,
    ) -> Self {
        Self {
            pii_service,
            run_id,
            token,
            client,
            recorder: Arc::new(recorder),
        }
    }

    pub fn run_id(&self) -> &str {
        // Built from a validated run id, which is visible ASCII.
        self.run_id.to_str().unwrap_or_default()
    }

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let mut summary = Summary {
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
                let detections = parts
                    .headers
                    .remove(PII_DETECTIONS)
                    .and_then(|value| value.to_str().ok()?.parse::<u64>().ok());
                if let Some(detections) = detections {
                    summary.fields.push(("pii_detections", detections.into()));
                }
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
        if ProcessRecorder::takes(&method, &path) {
            return Arc::clone(&self.recorder).handle(request).await;
        }
        // count_tokens is forwarded; whether the upstream supports it is the key proxy's
        // decision.
        match messages::route(&method, &path, true) {
            Route::Forward => self.forward(request, started).await,
            Route::Refuse(refusal) => {
                refusal.answer(&method, &path, started, [("run_id", self.run_id().into())])
            }
        }
    }
}
