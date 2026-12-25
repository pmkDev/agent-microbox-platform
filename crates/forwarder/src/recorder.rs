//! The receiving side of the box's process recorder (agent-microbox's
//! docs/process-recorder.md, protocol 1): a box with a host service starts its agent only
//! after its recorder has registered there, and ends it when a report is refused.
//!
//! The forwarder takes the records and drops them. It reads nothing of them, and no command
//! line gets into a log line.

use std::sync::{Arc, OnceLock};

use amp_hop::log;
use amp_hop::messages::{HopBody, refuse};
use amp_secret::Secret;
use http_body_util::{BodyExt, Full};
use hyper::body::{Bytes, Incoming};
use hyper::header::{self, HeaderMap, HeaderValue};
use hyper::{Method, Request, Response, StatusCode};
use rustls::crypto::SecureRandom;
use serde::Deserialize;
use subtle::ConstantTimeEq;

const REGISTER: &str = "/process-recorder/v1/register";
const RECORDS: &str = "/process-recorder/v1/records";
const PROTOCOL: u64 = 1;
const MAX_REGISTRATION: usize = 4 * 1024;
/// What the protocol asks a receiver to accept in one request.
const MAX_RECORDS: usize = 16 * 1024 * 1024;
const KEY_BYTES: usize = 32;

/// The one registration of a run's box.
pub struct ProcessRecorder {
    run_id: String,
    random: &'static dyn SecureRandom,
    /// Set by the first registration. That is the recorder's as far as the agent goes, which
    /// starts only after it. A `pre_start` hook of the repository's `.microbox.toml` runs
    /// earlier, in the same pod, and could register first; the recorder would then get 409
    /// and the run would not start (issue #106).
    key: OnceLock<Secret<String>>,
}

#[derive(Deserialize)]
struct Registration {
    protocol: u64,
}

impl ProcessRecorder {
    pub fn new(run_id: String, random: &'static dyn SecureRandom) -> Self {
        Self {
            run_id,
            random,
            key: OnceLock::new(),
        }
    }

    /// Whether [`ProcessRecorder::handle`] answers this request.
    pub fn takes(method: &Method, path: &str) -> bool {
        method == Method::POST && (path == REGISTER || path == RECORDS)
    }

    pub async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let (path, answered) = if parts.uri.path() == REGISTER {
            (REGISTER, self.register(body).await)
        } else {
            (RECORDS, self.records(&parts.headers, body).await)
        };
        answered.unwrap_or_else(|(status, message)| {
            log::event(
                "process_recorder_refused",
                [
                    ("path", path.into()),
                    ("status", status.as_u16().into()),
                    ("run_id", self.run_id.as_str().into()),
                ],
            );
            refuse(status, "invalid_request_error", message)
        })
    }

    async fn register(&self, body: Incoming) -> Result<Response<HopBody>, Refused> {
        let mut read = Vec::new();
        take(body, MAX_REGISTRATION, |data| read.extend_from_slice(data)).await?;
        match serde_json::from_slice(&read) {
            Ok(Registration { protocol: PROTOCOL }) => {}
            _ => return Err((StatusCode::BAD_REQUEST, "not a registration of protocol 1")),
        }
        let key = self.new_key()?;
        let answer = format!(r#"{{"key":"{}"}}"#, key.expose());
        if self.key.set(key).is_err() {
            return Err((StatusCode::CONFLICT, "a process recorder is registered"));
        }
        log::event(
            "process_recorder_registered",
            [("run_id", self.run_id.as_str().into())],
        );
        let mut response = answer_with(StatusCode::CREATED, answer);
        response.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        );
        Ok(response)
    }

    async fn records(
        &self,
        headers: &HeaderMap,
        body: Incoming,
    ) -> Result<Response<HopBody>, Refused> {
        if !self.is_recorder(headers) {
            return Err((StatusCode::UNAUTHORIZED, "not the process recorder"));
        }
        take(body, MAX_RECORDS, |_| ()).await?;
        Ok(answer_with(StatusCode::NO_CONTENT, String::new()))
    }

    /// Whether the request has the key, compared in constant time: the agent can ask too.
    fn is_recorder(&self, headers: &HeaderMap) -> bool {
        let given = headers
            .get(header::AUTHORIZATION)
            .and_then(|value| value.as_bytes().strip_prefix(b"Bearer "));
        match (self.key.get(), given) {
            (Some(key), Some(given)) => key.expose().as_bytes().ct_eq(given).into(),
            _ => false,
        }
    }

    fn new_key(&self) -> Result<Secret<String>, Refused> {
        let mut random = [0_u8; KEY_BYTES];
        if self.random.fill(&mut random).is_err() {
            return Err((StatusCode::SERVICE_UNAVAILABLE, "no randomness for a key"));
        }
        let random = Secret::new(random);
        let mut key = String::with_capacity(2 * KEY_BYTES);
        for byte in random.expose() {
            for digit in [byte >> 4, byte & 0xf] {
                key.push(char::from_digit(digit.into(), 16).unwrap_or('0'));
            }
        }
        Ok(Secret::new(key))
    }
}

/// The status and message of a request that is refused.
type Refused = (StatusCode, &'static str);

/// Reads `body`, handing its data to `sink`; refused once it is longer than `limit`.
async fn take(
    mut body: Incoming,
    limit: usize,
    mut sink: impl FnMut(&[u8]),
) -> Result<(), Refused> {
    let mut length = 0;
    while let Some(frame) = body.frame().await {
        let Ok(frame) = frame else {
            return Err((StatusCode::BAD_REQUEST, "the body broke off"));
        };
        if let Some(data) = frame.data_ref() {
            length += data.len();
            if length > limit {
                return Err((StatusCode::PAYLOAD_TOO_LARGE, "the body is too large"));
            }
            sink(data);
        }
    }
    Ok(())
}

fn answer_with(status: StatusCode, body: String) -> Response<HopBody> {
    let body = Full::new(Bytes::from(body)).map_err(|never| match never {});
    let mut response = Response::new(body.boxed());
    *response.status_mut() = status;
    response
}
