//! The forwarding: refuses everything but the Messages API, replaces the agent's
//! authentication with the run's identity, and passes the PII service's answer back as it
//! arrives.

use std::sync::Arc;
use std::time::Instant;

use amp_hop::messages::{
    self, HopBody, Route, copy_request_headers, refuse, strip_response_headers,
};
use amp_hop::request::{Observed, Summary};
use amp_hop::serve::Hop;
use http_body_util::BodyExt;
use hyper::body::Incoming;
use hyper::header::{HeaderMap, HeaderName};
use hyper::{Request, Response, StatusCode};

use crate::pii_service::{CallError, PiiService};
use crate::recorder::ProcessRecorder;

/// The PII service's count of PII values it detected in the request. It is logged as
/// `pii_detections` (the run's PII detection rate is computed from these lines) and
/// removed: it is the run's record, not the agent's.
const PII_DETECTIONS: HeaderName = HeaderName::from_static("x-amp-pii-detections");

pub struct Forwarder {
    pii_service: Arc<PiiService>,
    recorder: Arc<ProcessRecorder>,
}

impl Forwarder {
    pub fn new(pii_service: Arc<PiiService>, recorder: ProcessRecorder) -> Self {
        Self {
            pii_service,
            recorder: Arc::new(recorder),
        }
    }

    async fn forward(&self, request: Request<Incoming>, started: Instant) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let mut summary = Summary {
            method: parts.method.clone(),
            path: parts.uri.path().to_owned(),
            upstream: "pii-service".to_owned(),
            started,
            fields: vec![("run_id", self.pii_service.run_id().into())],
        };
        let path_and_query = parts
            .uri
            .path_and_query()
            .map_or(parts.uri.path(), |pq| pq.as_str());
        let mut headers = HeaderMap::new();
        copy_request_headers(&parts.headers, &mut headers);

        match self.pii_service.post(path_and_query, headers, body).await {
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
            Err(CallError::InvalidTarget) => {
                let response = refuse(
                    StatusCode::BAD_REQUEST,
                    "invalid_request_error",
                    "invalid request target",
                );
                summary.log(response.status(), &());
                response
            }
            Err(CallError::Unreachable) => {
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
            Route::Refuse(refusal) => refusal.answer(
                &method,
                &path,
                started,
                [("run_id", self.pii_service.run_id().into())],
            ),
        }
    }
}
