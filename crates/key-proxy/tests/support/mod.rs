//! Test support for the key proxy's seam: the real binary in a child process, a recording
//! upstream it forwards to, and a plain HTTP client for the caller's side.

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
use hyper_util::client::legacy::Client;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::{TokioExecutor, TokioIo};
use tokio::net::TcpListener;
use tokio::sync::mpsc as async_mpsc;

/// The credential the key proxy holds in these tests.
pub const DUMMY_SECRET: &str = "dummy-secret-0000";
/// A credential a caller presents, which must never reach the upstream.
pub const CALLER_SECRET: &str = "caller-dummy-1111";

pub const MESSAGES: &str = "/v1/messages";
pub const COUNT_TOKENS: &str = "/v1/messages/count_tokens";

pub type UpBody = BoxBody<Bytes, Infallible>;

/// A request as the upstream received it.
#[derive(Clone, Debug)]
pub struct Recorded {
    pub method: String,
    pub path_and_query: String,
    pub headers: HeaderMap,
    pub body: Bytes,
}

type Handler = dyn Fn(&Recorded) -> Response<UpBody> + Send + Sync;

/// An upstream that records every request and answers with `handler`.
pub struct Upstream {
    pub url: String,
    received: Arc<Mutex<Vec<Recorded>>>,
}

impl Upstream {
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

    /// An upstream that answers every request with a small Messages API reply.
    pub async fn replying() -> Self {
        Self::start(|_| json_response(200, MESSAGE_REPLY)).await
    }

    pub fn received(&self) -> Vec<Recorded> {
        self.received.lock().unwrap().clone()
    }
}

pub const MESSAGE_REPLY: &str = r#"{"id":"msg_1","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"hello"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":12,"output_tokens":3}}"#;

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

/// The real key proxy binary, started with a config file, its log lines captured.
pub struct KeyProxy {
    child: Child,
    pub addr: SocketAddr,
    pub dir: PathBuf,
    logs: Arc<Mutex<Vec<String>>>,
}

/// A fresh, empty directory for one test's files.
pub fn test_dir(name: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("key-proxy")
        .join(name);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// The config for an upstream at `url` with the credential in `dir/credential`.
pub fn config(dir: &Path, upstream_url: &str, header: &str, count_tokens: bool) -> String {
    format!(
        r#"listen = "127.0.0.1:0"

[upstream]
name = "test-upstream"
url = "{upstream_url}"
count_tokens = {count_tokens}

[credential]
file = "{}"
header = "{header}"
"#,
        dir.join("credential").display()
    )
}

/// The config for an upstream that needs no credential, such as Ollama: no `[credential]`
/// table, and `count_tokens` off.
pub fn config_without_credential(upstream_url: &str) -> String {
    format!(
        r#"listen = "127.0.0.1:0"

[upstream]
name = "ollama"
url = "{upstream_url}"
count_tokens = false
"#
    )
}

/// Runs the binary on `config_toml` to completion and returns its exit status and log lines.
pub fn run_to_exit(dir: &Path, config_toml: &str) -> (ExitStatus, String) {
    let config_path = dir.join("config.toml");
    std::fs::write(&config_path, config_toml).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_key-proxy"))
        .arg("--config")
        .arg(&config_path)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    let mut text = String::from_utf8_lossy(&output.stderr).into_owned();
    text.push_str(&String::from_utf8_lossy(&output.stdout));
    (output.status, text)
}

impl KeyProxy {
    /// Starts the key proxy in front of `upstream_url`, holding `credential`.
    pub fn start(name: &str, upstream_url: &str, credential: &str) -> Self {
        Self::start_with(name, credential, |dir| {
            config(dir, upstream_url, "x-api-key", true)
        })
    }

    pub fn start_with(
        name: &str,
        credential: &str,
        config_toml: impl FnOnce(&Path) -> String,
    ) -> Self {
        let dir = test_dir(name);
        std::fs::write(dir.join("credential"), format!("{credential}\n")).unwrap();
        let config_path = dir.join("config.toml");
        std::fs::write(&config_path, config_toml(&dir)).unwrap();
        let mut child = Command::new(env!("CARGO_BIN_EXE_key-proxy"))
            .arg("--config")
            .arg(&config_path)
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
                panic!("the key proxy did not start: {:?}", logs.lock().unwrap());
            }
        };
        Self {
            child,
            addr,
            dir,
            logs,
        }
    }

    pub fn url(&self, path: &str) -> String {
        format!("http://{}{path}", self.addr)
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
}

impl KeyProxy {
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
        panic!("the key proxy did not stop on SIGTERM");
    }
}

impl Drop for KeyProxy {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// What came back to the caller.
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

pub fn client() -> Client<HttpConnector, Full<Bytes>> {
    Client::builder(TokioExecutor::new()).build_http()
}

pub fn request(
    method: &str,
    url: &str,
    headers: &[(&str, &str)],
    body: &str,
) -> Request<Full<Bytes>> {
    let mut builder = Request::builder().method(method).uri(url);
    for (name, value) in headers {
        builder = builder.header(*name, *value);
    }
    builder
        .body(Full::new(Bytes::from(body.to_owned())))
        .unwrap()
}

pub async fn send(request: Request<Full<Bytes>>) -> Answer {
    let response = tokio::time::timeout(Duration::from_secs(10), client().request(request))
        .await
        .expect("no answer in time")
        .unwrap();
    let (parts, body) = response.into_parts();
    let body = body.collect().await.unwrap().to_bytes();
    Answer {
        status: parts.status.as_u16(),
        headers: parts.headers,
        body,
    }
}

pub const ASK: &str =
    r#"{"model":"m","max_tokens":16,"messages":[{"role":"user","content":"Say hello."}]}"#;

/// Headers of a caller holding its own (dummy) credential in every place one can go.
pub fn caller_headers() -> Vec<(&'static str, &'static str)> {
    vec![
        ("content-type", "application/json"),
        ("anthropic-version", "2023-06-01"),
        ("x-api-key", CALLER_SECRET),
        ("authorization", "Bearer caller-dummy-1111"),
        ("proxy-authorization", "Basic caller-dummy-1111"),
        ("cookie", "session=caller-dummy-1111"),
        ("x-goog-api-key", CALLER_SECRET),
    ]
}
