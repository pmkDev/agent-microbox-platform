//! The forwarder's only upstream, called as the run: with the pod's service-account token and
//! the run id, and with nothing of the box's that could name another caller or run.

use amp_hop::credential::CredentialFile;
use amp_hop::messages::HopClient;
use hyper::body::Incoming;
use hyper::header::{HeaderMap, HeaderName, HeaderValue};
use hyper::{Method, Request, Response, Uri};

/// The header that names the run to the PII service.
const RUN_ID: HeaderName = HeaderName::from_static("x-run-id");

pub struct PiiService {
    url: String,
    run_id: HeaderValue,
    token: CredentialFile,
    client: HopClient,
}

/// Why there is no answer.
pub enum CallError {
    /// The path is not one a request can have.
    InvalidTarget,
    Unreachable,
}

impl PiiService {
    /// `run_id` has been validated, so it is a valid header value.
    pub fn new(url: String, run_id: HeaderValue, token: CredentialFile, client: HopClient) -> Self {
        Self {
            url,
            run_id,
            token,
            client,
        }
    }

    pub fn run_id(&self) -> &str {
        // Built from a validated run id, which is visible ASCII.
        self.run_id.to_str().unwrap_or_default()
    }

    /// Posts `body` with `headers`, to which it adds who is calling.
    pub async fn post(
        &self,
        path_and_query: &str,
        headers: HeaderMap,
        body: Incoming,
    ) -> Result<Response<Incoming>, CallError> {
        let uri = format!("{}{path_and_query}", self.url)
            .parse::<Uri>()
            .map_err(|_| CallError::InvalidTarget)?;
        let mut request = Request::new(body);
        *request.method_mut() = Method::POST;
        *request.uri_mut() = uri;
        *request.headers_mut() = headers;
        let (name, value) = self.token.header();
        request.headers_mut().insert(name, value);
        request.headers_mut().insert(RUN_ID, self.run_id.clone());
        self.client
            .request(request)
            .await
            .map_err(|_| CallError::Unreachable)
    }
}
