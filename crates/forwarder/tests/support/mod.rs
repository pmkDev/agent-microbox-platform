//! Test support for the forwarder's seam: the real binary in a child process, serving TLS
//! for `host.microsandbox.internal` with a certificate from a test CA; a TLS client that
//! trusts only that CA, as the runtime does; and a recording stand-in for the PII service.

#![allow(dead_code, clippy::unwrap_used, clippy::expect_used)]

use std::convert::Infallible;
use std::io::{BufRead, BufReader};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{Arc, Mutex, mpsc};
use std::task::{Context, Poll};
use std::time::Duration;

use http_body_util::combinators::BoxBody;
use http_body_util::{BodyExt, Full};
use hyper::body::{Body, Bytes, Frame, Incoming};
use hyper::header::HeaderMap;
use hyper::service::service_fn;
use hyper::{Request, Response};
use hyper_util::rt::TokioIo;
use rustls::RootCertStore;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, ServerName};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::mpsc as async_mpsc;
use tokio_rustls::TlsConnector;

/// The name the box reaches the forwarder by (agent-microbox's host-service entry).
pub const HOST_SERVICE_NAME: &str = "host.microsandbox.internal";
/// The pod's projected service-account token in these tests.
pub const SA_TOKEN: &str = "dummy-sa-token-0000";
/// The credential the agent in the box presents, which must never pass the forwarder.
pub const AGENT_SECRET: &str = "dummy-secret-0000";
/// The run id the forwarder is configured with.
pub const RUN_ID: &str = "run-0001";

pub const MESSAGES: &str = "/v1/messages";
pub const COUNT_TOKENS: &str = "/v1/messages/count_tokens";

pub const ASK: &str =
    r#"{"model":"m","max_tokens":16,"messages":[{"role":"user","content":"Say hello."}]}"#;

pub const MESSAGE_REPLY: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"hello"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":12,"output_tokens":3}}"#;

pub type UpBody = BoxBody<Bytes, Infallible>;

/// A fresh, empty directory for one test's files.
pub fn test_dir(name: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("forwarder")
        .join(name);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn openssl(dir: &Path, args: &[&str]) {
    let output = Command::new("openssl")
        .args(args)
        .current_dir(dir)
        .stdin(Stdio::null())
        .output()
        .expect("the openssl command line tool is required to make test certificates");
    assert!(
        output.status.success(),
        "openssl {args:?}: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

/// A test CA and a server certificate it signed: `dir/<prefix>ca.pem` (certificate only),
/// `dir/<prefix>tls.crt` and `dir/<prefix>tls.key`.
pub fn make_certificates(dir: &Path, prefix: &str, dns_name: &str) {
    let ca_key = format!("{prefix}ca.key");
    let ca = format!("{prefix}ca.pem");
    let key = format!("{prefix}tls.key");
    let csr = format!("{prefix}tls.csr");
    let crt = format!("{prefix}tls.crt");
    let ext = format!("{prefix}tls.ext");
    let ec = [
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-nodes",
    ];
    let mut args = vec!["req", "-x509"];
    args.extend(ec);
    args.extend([
        "-keyout",
        &ca_key,
        "-out",
        &ca,
        "-days",
        "1",
        "-subj",
        "/CN=AMP forwarder test CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign",
    ]);
    openssl(dir, &args);
    let mut args = vec!["req"];
    args.extend(ec);
    let subject = format!("/CN={dns_name}");
    args.extend(["-keyout", &key, "-out", &csr, "-subj", &subject]);
    openssl(dir, &args);
    std::fs::write(
        dir.join(&ext),
        format!(
            "subjectAltName=DNS:{dns_name}\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n"
        ),
    )
    .unwrap();
    openssl(
        dir,
        &[
            "x509",
            "-req",
            "-in",
            &csr,
            "-CA",
            &ca,
            "-CAkey",
            &ca_key,
            "-set_serial",
            "1",
            "-days",
            "1",
            "-extfile",
            &ext,
            "-out",
            &crt,
        ],
    );
}

/// The config for a forwarder in `dir` in front of `pii_url`.
pub fn config(dir: &Path, pii_url: &str) -> String {
    format!(
        r#"listen = "127.0.0.1:0"

[tls]
certificate = "{dir}/tls.crt"
key = "{dir}/tls.key"

[pii_service]
url = "{pii_url}"

[token]
file = "{dir}/token"
"#,
        dir = dir.display()
    )
}

/// Writes the certificates, the token and `config_toml` into `dir`; returns the config path.
pub fn prepare(dir: &Path, config_toml: &str) -> PathBuf {
    if !dir.join("tls.crt").exists() {
        make_certificates(dir, "", HOST_SERVICE_NAME);
    }
    if !dir.join("token").exists() {
        std::fs::write(dir.join("token"), format!("{SA_TOKEN}\n")).unwrap();
    }
    std::fs::create_dir_all(dir.join("recorder")).unwrap();
    let path = dir.join("config.toml");
    std::fs::write(&path, config_toml).unwrap();
    path
}

/// The command line for the config at `path`, as [`prepare`] returns it.
pub fn arguments<'a>(path: &'a str, run_id: &'a str) -> Vec<&'a str> {
    let directory = path.strip_suffix("config.toml").unwrap();
    vec![
        "--config",
        path,
        "--run-id",
        run_id,
        "--recorder-dir",
        directory,
    ]
}

/// Runs the binary with `args` to completion and returns its exit status and output.
pub fn run_to_exit(args: &[&str]) -> (ExitStatus, String) {
    let output = Command::new(env!("CARGO_BIN_EXE_forwarder"))
        .args(args)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    let mut text = String::from_utf8_lossy(&output.stderr).into_owned();
    text.push_str(&String::from_utf8_lossy(&output.stdout));
    (output.status, text)
}

/// The real forwarder binary, its log lines captured.
pub struct Forwarder {
    child: Child,
    pub addr: SocketAddr,
    pub dir: PathBuf,
    run_id: String,
    logs: Arc<Mutex<Vec<String>>>,
}

impl Forwarder {
    /// A forwarder for [`RUN_ID`] in front of `pii_url`.
    pub fn start(name: &str, pii_url: &str) -> Self {
        Self::start_with(name, RUN_ID, |dir| config(dir, pii_url))
    }

    /// A forwarder for `run_id`; `config_toml` gets the test's directory.
    pub fn start_with(name: &str, run_id: &str, config_toml: impl FnOnce(&Path) -> String) -> Self {
        let dir = test_dir(name);
        prepare(&dir, &config_toml(&dir));
        Self::spawn(dir, run_id)
    }

    /// Kills it and starts it again on the same files, as the kubelet does with a container
    /// that ended.
    pub fn restarted(mut self) -> Self {
        self.child.kill().unwrap();
        self.child.wait().unwrap();
        Self::spawn(self.dir.clone(), &self.run_id)
    }

    fn spawn(dir: PathBuf, run_id: &str) -> Self {
        let mut child = Command::new(env!("CARGO_BIN_EXE_forwarder"))
            .arg("--config")
            .arg(dir.join("config.toml"))
            .arg("--run-id")
            .arg(run_id)
            .arg("--recorder-dir")
            .arg(dir.join("recorder"))
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let logs = Arc::new(Mutex::new(Vec::new()));
        let (listening, addr) = mpsc::channel();
        for stream in [
            Box::new(child.stderr.take().unwrap()) as Box<dyn std::io::Read + Send>,
            Box::new(child.stdout.take().unwrap()),
        ] {
            let logs = Arc::clone(&logs);
            let listening = listening.clone();
            std::thread::spawn(move || {
                for line in BufReader::new(stream).lines() {
                    let Ok(line) = line else { return };
                    if let Ok(event) = serde_json::from_str::<serde_json::Value>(&line)
                        && event["event"] == "listening"
                        && let Some(addr) = event["addr"].as_str()
                    {
                        let _ = listening.send(addr.parse::<SocketAddr>().unwrap());
                    }
                    logs.lock().unwrap().push(line);
                }
            });
        }
        let addr = match addr.recv_timeout(Duration::from_secs(10)) {
            Ok(addr) => addr,
            Err(_) => {
                let _ = child.kill();
                panic!("the forwarder did not start: {:?}", logs.lock().unwrap());
            }
        };
        Self {
            child,
            addr,
            dir,
            run_id: run_id.to_owned(),
            logs,
        }
    }

    /// Every line the process wrote so far, stdout and stderr.
    pub fn logs(&self) -> Vec<String> {
        self.logs.lock().unwrap().clone()
    }

    /// The log lines of `event`, parsed. Waits briefly, since a line is written when a
    /// response body ends.
    pub async fn events(&self, event: &str, at_least: usize) -> Vec<serde_json::Value> {
        for _ in 0..200 {
            let found: Vec<serde_json::Value> = self
                .logs()
                .iter()
                .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
                .filter(|value| value["event"] == event)
                .collect();
            if found.len() >= at_least {
                return found;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!(
            "fewer than {at_least} {event:?} log lines: {:?}",
            self.logs()
        );
    }

    /// Sends SIGTERM and waits for the process to exit.
    pub fn terminate(&mut self) -> ExitStatus {
        let pid = self.child.id().to_string();
        // The shell's own `kill`: a box has no program of that name (docs/own-repository.md).
        let kill = ["-c", "kill -TERM \"$0\"", &pid];
        let sent = Command::new("sh").args(kill).status().unwrap();
        assert!(sent.success());
        for _ in 0..500 {
            if let Some(status) = self.child.try_wait().unwrap() {
                return status;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("the forwarder did not stop on SIGTERM");
    }

    /// Sends `request` the way the runtime does: TLS to the forwarder's port, verified for
    /// [`HOST_SERVICE_NAME`] against the test CA only.
    pub async fn send(&self, request: Request<Full<Bytes>>) -> Answer {
        let response = self.open(request).await;
        let (parts, body) = response.into_parts();
        let body = tokio::time::timeout(Duration::from_secs(10), body.collect())
            .await
            .expect("the body did not end in time")
            .unwrap()
            .to_bytes();
        Answer {
            status: parts.status.as_u16(),
            headers: parts.headers,
            body,
        }
    }

    /// Like [`Forwarder::send`], but returns as soon as the response head arrived.
    pub async fn open(&self, request: Request<Full<Bytes>>) -> Response<Incoming> {
        let ca = self.dir.join("ca.pem");
        let stream = tls_connect(self.addr, &ca, HOST_SERVICE_NAME)
            .await
            .expect("a TLS connection to the forwarder");
        let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
            .await
            .unwrap();
        tokio::spawn(connection);
        tokio::time::timeout(Duration::from_secs(10), sender.send_request(request))
            .await
            .expect("no answer in time")
            .unwrap()
    }
}

impl Drop for Forwarder {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// A TLS connection to `addr` that trusts only the CA in `ca_file` and expects `name`.
pub async fn tls_connect(
    addr: SocketAddr,
    ca_file: &Path,
    name: &str,
) -> std::io::Result<tokio_rustls::client::TlsStream<TcpStream>> {
    tls_connect_offering(addr, ca_file, name, &[]).await
}

/// Like [`tls_connect`], offering `alpn` (in order of preference) in the handshake.
pub async fn tls_connect_offering(
    addr: SocketAddr,
    ca_file: &Path,
    name: &str,
    alpn: &[&[u8]],
) -> std::io::Result<tokio_rustls::client::TlsStream<TcpStream>> {
    let mut roots = RootCertStore::empty();
    for certificate in CertificateDer::pem_file_iter(ca_file).unwrap() {
        roots.add(certificate.unwrap()).unwrap();
    }
    let mut config = rustls::ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::aws_lc_rs::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .unwrap()
    .with_root_certificates(roots)
    .with_no_client_auth();
    config.alpn_protocols = alpn.iter().map(|protocol| protocol.to_vec()).collect();
    let tcp = TcpStream::connect(addr).await?;
    let name = ServerName::try_from(name.to_owned()).unwrap();
    TlsConnector::from(Arc::new(config))
        .connect(name, tcp)
        .await
}

/// What came back to the agent.
pub struct Answer {
    pub status: u16,
    pub headers: HeaderMap,
    pub body: Bytes,
}

impl Answer {
    /// Status, headers and body as one string, to search for leaked values.
    pub fn everything(&self) -> String {
        let headers: Vec<String> = self
            .headers
            .iter()
            .map(|(name, value)| format!("{name}: {}", String::from_utf8_lossy(value.as_bytes())))
            .collect();
        format!(
            "{}\n{}\n{}",
            self.status,
            headers.join("\n"),
            String::from_utf8_lossy(&self.body)
        )
    }
}

pub fn request(
    method: &str,
    path: &str,
    headers: &[(&str, &str)],
    body: &str,
) -> Request<Full<Bytes>> {
    let mut builder = Request::builder()
        .method(method)
        .uri(path)
        .header("host", "host.microsandbox.internal");
    for (name, value) in headers {
        builder = builder.header(*name, *value);
    }
    builder
        .body(Full::new(Bytes::from(body.to_owned())))
        .unwrap()
}

/// Headers of an agent holding its (dummy) credential in every place one can go, and
/// trying to name a run and a session of its own.
pub fn agent_headers() -> Vec<(&'static str, &'static str)> {
    vec![
        ("content-type", "application/json"),
        ("anthropic-version", "2023-06-01"),
        ("anthropic-beta", "tools-2024-04-04"),
        ("user-agent", "claude-cli/test"),
        ("x-api-key", AGENT_SECRET),
        ("authorization", "Bearer dummy-secret-0000"),
        ("proxy-authorization", "Basic dummy-secret-0000"),
        ("cookie", "session=dummy-secret-0000"),
        ("x-goog-api-key", AGENT_SECRET),
        ("x-run-id", "run-forged"),
        ("x-amp-session", "session-forged"),
        ("x-amp-visitor", "visitor-forged"),
    ]
}

/// A request as the PII service stand-in received it.
#[derive(Clone, Debug)]
pub struct Recorded {
    pub method: String,
    pub path_and_query: String,
    pub headers: HeaderMap,
    pub body: Bytes,
}

type Handler = dyn Fn(&Recorded) -> Response<UpBody> + Send + Sync;

/// A plain HTTP stand-in for the PII service that records every request and answers with
/// `handler`.
pub struct PiiService {
    pub url: String,
    received: Arc<Mutex<Vec<Recorded>>>,
}

impl PiiService {
    pub async fn start(
        handler: impl Fn(&Recorded) -> Response<UpBody> + Send + Sync + 'static,
    ) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let received = Arc::new(Mutex::new(Vec::new()));
        let handler: Arc<Handler> = Arc::new(handler);
        let log = Arc::clone(&received);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let handler = Arc::clone(&handler);
                let log = Arc::clone(&log);
                tokio::spawn(async move {
                    let service = service_fn(move |request: Request<Incoming>| {
                        let handler = Arc::clone(&handler);
                        let log = Arc::clone(&log);
                        async move {
                            let (parts, body) = request.into_parts();
                            let body = body
                                .collect()
                                .await
                                .map(|b| b.to_bytes())
                                .unwrap_or_default();
                            let recorded = Recorded {
                                method: parts.method.to_string(),
                                path_and_query: parts
                                    .uri
                                    .path_and_query()
                                    .map(ToString::to_string)
                                    .unwrap_or_default(),
                                headers: parts.headers,
                                body,
                            };
                            let response = handler(&recorded);
                            log.lock().unwrap().push(recorded);
                            Ok::<_, Infallible>(response)
                        }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(stream), service)
                        .await;
                });
            }
        });
        Self { url, received }
    }

    /// A stand-in that answers every request with a small Messages API reply.
    pub async fn replying() -> Self {
        Self::start(|_| json_response(200, MESSAGE_REPLY)).await
    }

    pub fn received(&self) -> Vec<Recorded> {
        self.received.lock().unwrap().clone()
    }
}

pub fn json_response(status: u16, body: &'static str) -> Response<UpBody> {
    Response::builder()
        .status(status)
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from_static(body.as_bytes())).boxed())
        .unwrap()
}

/// A body the test feeds chunk by chunk; it ends when the sender is dropped.
pub struct ChannelBody(pub async_mpsc::UnboundedReceiver<Bytes>);

impl Body for ChannelBody {
    type Data = Bytes;
    type Error = Infallible;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Infallible>>> {
        self.0
            .poll_recv(cx)
            .map(|chunk| chunk.map(|data| Ok(Frame::data(data))))
    }
}
