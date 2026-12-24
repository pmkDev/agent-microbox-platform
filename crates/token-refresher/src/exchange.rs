//! One exchange at Anthropic's token endpoint: the RFC 7523 grant, as Anthropic documents
//! it for workload identity federation.

use std::time::Duration;

use amp_hop::messages::{self, HopClient};
use amp_secret::Secret;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::{Bytes, Incoming};
use hyper::{Request, Response, header};
use serde::{Deserialize, Serialize};
use zeroize::Zeroizing;

use crate::config;

const GRANT_TYPE: &str = "urn:ietf:params:oauth:grant-type:jwt-bearer";
const TIMEOUT: Duration = Duration::from_secs(30);
/// An answer is a token of some hundred bytes and little else.
const MAX_ANSWER: usize = 64 * 1024;
/// The longest error type that is logged.
const MAX_KIND: usize = 64;

/// A token, and how long it lives.
pub struct Token {
    pub value: Secret<String>,
    pub lifetime: Duration,
}

/// Why there is no token. Carries nothing that could hold one.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    /// The HTTP status, when Anthropic answered.
    pub status: Option<u16>,
    /// Anthropic's error type, or the refresher's own word for it.
    pub kind: Option<String>,
}

impl Failure {
    fn new(status: Option<u16>, kind: &str) -> Self {
        Self {
            status,
            kind: Some(kind.to_owned()),
        }
    }

    /// Whether Anthropic judged the identity token, which it accepts only once. It did not
    /// when it never answered or was busy.
    pub fn is_verdict(&self) -> bool {
        self.status
            .is_some_and(|status| status != 429 && status < 500)
    }
}

#[derive(Serialize)]
struct Grant<'a> {
    grant_type: &'static str,
    assertion: &'a str,
    federation_rule_id: &'a str,
    organization_id: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    service_account_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    workspace_id: Option<&'a str>,
}

/// Borrowed from the answer's buffer, so that parsing makes no copy of the token. A token
/// with a JSON escape cannot be borrowed and is refused, which no real one has.
#[derive(Deserialize)]
struct Accepted<'a> {
    access_token: &'a str,
    expires_in: u64,
}

#[derive(Deserialize)]
struct Refused {
    error: RefusedError,
}

#[derive(Deserialize)]
struct RefusedError {
    #[serde(rename = "type")]
    kind: String,
}

pub struct Exchange {
    config: config::Exchange,
    client: HopClient<Full<Bytes>>,
}

impl Exchange {
    pub fn new(config: config::Exchange) -> std::io::Result<Self> {
        Ok(Self {
            config,
            client: messages::client()?,
        })
    }

    /// Presents `identity` and returns the token Anthropic gives for it.
    pub async fn token(&self, identity: &Secret<String>) -> Result<Token, Failure> {
        let request = self.request(identity)?;
        match tokio::time::timeout(TIMEOUT, self.answer(request)).await {
            Ok(answer) => answer,
            Err(_) => Err(Failure::new(None, "timeout")),
        }
    }

    fn request(&self, identity: &Secret<String>) -> Result<Request<Full<Bytes>>, Failure> {
        let unusable = |_| Failure::new(None, "unusable_request");
        let grant = Grant {
            grant_type: GRANT_TYPE,
            assertion: identity.expose(),
            federation_rule_id: &self.config.federation_rule_id,
            organization_id: &self.config.organization_id,
            service_account_id: self.config.service_account_id.as_deref(),
            workspace_id: self.config.workspace_id.as_deref(),
        };
        // Pre-sized, so that writing never reallocates and leaves no unwiped copy; wiped when
        // the request is dropped.
        let mut body = Zeroizing::new(Vec::with_capacity(identity.expose().len() + 4096));
        serde_json::to_writer(&mut *body, &grant).map_err(unusable)?;
        Request::post(format!("{}/v1/oauth/token", self.config.url))
            .header(header::CONTENT_TYPE, "application/json")
            .body(Full::new(Bytes::from_owner(body)))
            .map_err(|_| Failure::new(None, "unusable_request"))
    }

    async fn answer(&self, request: Request<Full<Bytes>>) -> Result<Token, Failure> {
        let response = self
            .client
            .request(request)
            .await
            .map_err(|_| Failure::new(None, "unreachable"))?;
        let status = response.status().as_u16();
        let body = read(response)
            .await
            .ok_or_else(|| Failure::new(Some(status), "unusable_answer"))?;
        if status != 200 {
            return Err(Failure {
                status: Some(status),
                kind: error_kind(&body),
            });
        }
        let unusable = || Failure::new(Some(status), "unusable_answer");
        let accepted: Accepted<'_> = serde_json::from_slice(&body).map_err(|_| unusable())?;
        let token = accepted.access_token;
        // What the key proxy takes: one token of visible ASCII.
        if token.is_empty()
            || !token.bytes().all(|byte| byte.is_ascii_graphic())
            || accepted.expires_in == 0
        {
            return Err(unusable());
        }
        Ok(Token {
            value: Secret::new(token.to_owned()),
            lifetime: Duration::from_secs(accepted.expires_in),
        })
    }
}

/// The whole body in one buffer that is wiped on drop; None when it is too long or breaks
/// off.
async fn read(response: Response<Incoming>) -> Option<Zeroizing<Vec<u8>>> {
    let mut body = Limited::new(response.into_body(), MAX_ANSWER);
    // Pre-sized to the limit, so that it never reallocates and leaves no unwiped copy.
    let mut bytes = Zeroizing::new(Vec::with_capacity(MAX_ANSWER));
    while let Some(frame) = body.frame().await {
        if let Ok(data) = frame.ok()?.into_data() {
            bytes.extend_from_slice(&data);
        }
    }
    Some(bytes)
}

/// Anthropic's error type, only if it looks like one: nothing else of an answer is logged.
fn error_kind(body: &[u8]) -> Option<String> {
    let kind = serde_json::from_slice::<Refused>(body).ok()?.error.kind;
    let plain = |byte: u8| byte.is_ascii_lowercase() || byte == b'_';
    (!kind.is_empty() && kind.len() <= MAX_KIND && kind.bytes().all(plain)).then_some(kind)
}
