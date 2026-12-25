//! The receiving side of the box's process recorder (agent-microbox's
//! docs/process-recorder.md, protocol 1): a box with a host service starts its agent only
//! after its recorder has registered there, and ends it when a report is refused.
//!
//! The forwarder decides who the recorder is and passes its reports on to the PII service,
//! which puts them into the run log (ADR-0017). It reads nothing of them, and no command line
//! gets into a log line. It confirms a report only once the PII service has stored it.

use std::fs::{self, OpenOptions};
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};

use amp_hop::log;
use amp_hop::messages::{HopBody, refuse};
use amp_secret::Secret;
use aws_lc_rs::digest::{SHA256, SHA256_OUTPUT_LEN, digest};
use http_body_util::{BodyExt, Full};
use hyper::body::{Body, Bytes, Incoming};
use hyper::header::{self, HeaderMap, HeaderValue};
use hyper::{Method, Request, Response, StatusCode};
use rustls::crypto::SecureRandom;
use serde::Deserialize;
use subtle::ConstantTimeEq;

use crate::pii_service::PiiService;

const REGISTER: &str = "/process-recorder/v1/register";
const RECORDS: &str = "/process-recorder/v1/records";
/// The PII service's path for them.
const PROCESS_RECORDS: &str = "/amp/v1/process-records";
const PROTOCOL: u64 = 1;
const MAX_REGISTRATION: usize = 4 * 1024;
/// What the protocol asks a receiver to accept in one request.
const MAX_RECORDS: usize = 16 * 1024 * 1024;
const KEY_BYTES: usize = 32;

/// Who a run's process recorder is: the first that registers, for as long as the pod lives.
///
/// That is the box's recorder as far as the agent goes, which starts only after it. A
/// `pre_start` hook of the repository's `.microbox.toml` runs earlier, in the same pod, and
/// could register first; the recorder would then get 409 and the run would not start (issue
/// #106).
///
/// A file in a directory of the pod's that only the forwarder has holds the SHA-256 of the
/// recorder's key. So a forwarder that restarts knows its recorder again, and lets nobody
/// else register.
pub struct Registration {
    file: PathBuf,
    /// `None` when the file holds no digest, because the process ended while it wrote it:
    /// then nobody is the recorder, and nobody can become it.
    key: OnceLock<Option<KeyDigest>>,
}

type KeyDigest = [u8; SHA256_OUTPUT_LEN];

impl Registration {
    /// `directory` is this run's and nobody else's, and stays when this process ends.
    pub fn open(directory: &Path) -> std::io::Result<Self> {
        let file = directory.join("registration");
        let key = OnceLock::new();
        match fs::read(&file) {
            Ok(digest) => {
                let _ = key.set(digest.try_into().ok());
            }
            Err(error) if error.kind() == ErrorKind::NotFound && directory.is_dir() => {}
            Err(error) => return Err(error),
        }
        Ok(Self { file, key })
    }

    /// Makes the holder of `key` the recorder, unless there is one.
    fn take(&self, key: &Secret<String>) -> Result<(), Refused> {
        let taken = (StatusCode::CONFLICT, "a process recorder is registered");
        let failed = (StatusCode::SERVICE_UNAVAILABLE, "cannot keep a key");
        let digest = key_digest(key.expose().as_bytes());
        // Creating the file decides, before anybody gets a key.
        let mut options = OpenOptions::new();
        let mut file = match options.write(true).create_new(true).open(&self.file) {
            Ok(file) => file,
            Err(error) if error.kind() == ErrorKind::AlreadyExists => return Err(taken),
            Err(_) => return Err(failed),
        };
        file.write_all(&digest).map_err(|_| failed)?;
        self.key.set(Some(digest)).map_err(|_| taken)
    }

    /// Whether `headers` have the recorder's key, compared in constant time: the agent can
    /// ask too.
    fn is_of(&self, headers: &HeaderMap) -> bool {
        let given = headers
            .get(header::AUTHORIZATION)
            .and_then(|value| value.as_bytes().strip_prefix(b"Bearer "));
        match (self.key.get(), given) {
            (Some(Some(key)), Some(given)) => key.ct_eq(key_digest(given).as_slice()).into(),
            _ => false,
        }
    }
}

fn key_digest(key: &[u8]) -> KeyDigest {
    let mut bytes = [0; SHA256_OUTPUT_LEN];
    bytes.copy_from_slice(digest(&SHA256, key).as_ref());
    bytes
}

/// What the forwarder answers the recorder.
pub struct ProcessRecorder {
    pii_service: Arc<PiiService>,
    random: &'static dyn SecureRandom,
    registration: Registration,
}

#[derive(Deserialize)]
struct Hello {
    protocol: u64,
}

impl ProcessRecorder {
    pub fn new(
        pii_service: Arc<PiiService>,
        random: &'static dyn SecureRandom,
        registration: Registration,
    ) -> Self {
        Self {
            pii_service,
            random,
            registration,
        }
    }

    /// Whether [`ProcessRecorder::handle`] answers this request.
    pub fn takes(method: &Method, path: &str) -> bool {
        method == Method::POST && (path == REGISTER || path == RECORDS)
    }

    pub async fn handle(self: Arc<Self>, request: Request<Incoming>) -> Response<HopBody> {
        let (parts, body) = request.into_parts();
        let mut upstream_status = None;
        let (path, answered) = if parts.uri.path() == REGISTER {
            (REGISTER, self.register(body).await)
        } else {
            let answered = self.records(&parts.headers, body, &mut upstream_status);
            (RECORDS, answered.await)
        };
        answered.unwrap_or_else(|(status, message)| {
            log::event(
                "process_recorder_refused",
                [
                    ("path", path.into()),
                    ("status", status.as_u16().into()),
                    ("upstream_status", upstream_status.into()),
                    ("run_id", self.pii_service.run_id().into()),
                ],
            );
            refuse(status, "invalid_request_error", message)
        })
    }

    async fn register(&self, body: Incoming) -> Result<Response<HopBody>, Refused> {
        let mut read = Vec::new();
        take(body, MAX_REGISTRATION, |data| read.extend_from_slice(data)).await?;
        match serde_json::from_slice(&read) {
            Ok(Hello { protocol: PROTOCOL }) => {}
            _ => return Err((StatusCode::BAD_REQUEST, "not a registration of protocol 1")),
        }
        let key = self.new_key()?;
        let answer = format!(r#"{{"key":"{}"}}"#, key.expose());
        self.registration.take(&key)?;
        log::event(
            "process_recorder_registered",
            [("run_id", self.pii_service.run_id().into())],
        );
        let mut response = answer_with(StatusCode::CREATED, answer);
        response.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        );
        Ok(response)
    }

    /// Passes a report on. The recorder repeats it after a 5xx, for 30 seconds, and ends the
    /// run after anything else that is not a success.
    async fn records(
        &self,
        headers: &HeaderMap,
        body: Incoming,
        upstream_status: &mut Option<u16>,
    ) -> Result<Response<HopBody>, Refused> {
        if !self.registration.is_of(headers) {
            return Err((StatusCode::UNAUTHORIZED, "not the process recorder"));
        }
        // The recorder always says how long a report is.
        let fits = |length| usize::try_from(length).is_ok_and(|length| length <= MAX_RECORDS);
        if !body.size_hint().exact().is_some_and(fits) {
            take(body, MAX_RECORDS, |_| ()).await?;
            return Err((StatusCode::PAYLOAD_TOO_LARGE, "a report needs a length"));
        }
        let json = (
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        );
        let answer = self
            .pii_service
            .post(PROCESS_RECORDS, HeaderMap::from_iter([json]), body)
            .await
            .map_err(|_| {
                (
                    StatusCode::SERVICE_UNAVAILABLE,
                    "the PII service is unreachable",
                )
            })?;
        let status = answer.status();
        *upstream_status = Some(status.as_u16());
        // Read, so that the connection can be used again.
        let _ = answer.into_body().collect().await;
        match status {
            status if status.is_success() => Ok(answer_with(StatusCode::NO_CONTENT, String::new())),
            // The same report gets the same answer: the log is full, or this is no report.
            StatusCode::BAD_REQUEST | StatusCode::FORBIDDEN | StatusCode::PAYLOAD_TOO_LARGE => {
                Err((status, "the run log does not take the report"))
            }
            _ => Err((
                StatusCode::SERVICE_UNAVAILABLE,
                "the run log does not take the report now",
            )),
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
