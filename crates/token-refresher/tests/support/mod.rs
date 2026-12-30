//! Test support for the token refresher's seam: the real binary in a child process and a
//! stand-in for Anthropic's token endpoint.

#![allow(dead_code, clippy::unwrap_used, clippy::expect_used)]

use std::collections::VecDeque;
use std::convert::Infallible;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use http_body_util::{BodyExt, Full};
use hyper::body::{Bytes, Incoming};
use hyper::service::service_fn;
use hyper::{Request, Response};
use hyper_util::rt::TokioIo;
use serde_json::{Value, json};
use tokio::net::TcpListener;

pub const RULE: &str = "fdrl_dummy0000";
pub const ORGANIZATION: &str = "00000000-0000-0000-0000-000000000000";
pub const SERVICE_ACCOUNT: &str = "svac_dummy0000";

/// One answer of the endpoint: status and body.
pub type Reply = (u16, String);

/// An accepted exchange: the `n`th token, valid for `expires_in` seconds.
pub fn accepted(n: u32, expires_in: u64) -> Reply {
    let body = json!({
        "access_token": format!("sk-ant-oat01-dummy-{n:04}"),
        "token_type": "Bearer",
        "expires_in": expires_in,
        "scope": "workspace:developer",
    });
    (200, body.to_string())
}

/// An error in Anthropic's shape.
pub fn refused(status: u16, kind: &str) -> Reply {
    let body =
        json!({"type": "error", "error": {"type": kind, "message": "Authentication failed"}});
    (status, body.to_string())
}

/// Anthropic's token endpoint, which gives its `replies` in order and repeats the last one.
pub struct Endpoint {
    pub url: String,
    exchanges: Arc<Mutex<Vec<Value>>>,
}

impl Endpoint {
    pub async fn start(replies: Vec<Reply>) -> Self {
        Self::on(TcpListener::bind("127.0.0.1:0").await.unwrap(), replies)
    }

    pub fn on(listener: TcpListener, replies: Vec<Reply>) -> Self {
        let url = format!("http://{}", listener.local_addr().unwrap());
        let exchanges = Arc::new(Mutex::new(Vec::new()));
        let replies = Arc::new(Mutex::new(VecDeque::from(replies)));
        let log = Arc::clone(&exchanges);
        tokio::spawn(async move {
            while let Ok((stream, _)) = listener.accept().await {
                let (log, replies) = (Arc::clone(&log), Arc::clone(&replies));
                tokio::spawn(async move {
                    let service = service_fn(move |request: Request<Incoming>| {
                        let (log, replies) = (Arc::clone(&log), Arc::clone(&replies));
                        async move { Ok::<_, Infallible>(answer(request, &log, &replies).await) }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(stream), service)
                        .await;
                });
            }
        });
        Self { url, exchanges }
    }

    /// The bodies of the exchanges it received.
    pub fn exchanges(&self) -> Vec<Value> {
        self.exchanges.lock().unwrap().clone()
    }

    pub fn assertions(&self) -> Vec<String> {
        let of = |e: &Value| e["assertion"].as_str().unwrap().to_owned();
        self.exchanges().iter().map(of).collect()
    }
}

async fn answer(
    request: Request<Incoming>,
    log: &Mutex<Vec<Value>>,
    replies: &Mutex<VecDeque<Reply>>,
) -> Response<Full<Bytes>> {
    assert_eq!(request.method(), "POST");
    assert_eq!(request.uri().path(), "/v1/oauth/token");
    assert_eq!(request.headers()["content-type"], "application/json");
    let body = request.into_body().collect().await.unwrap().to_bytes();
    log.lock()
        .unwrap()
        .push(serde_json::from_slice(&body).unwrap());
    let (status, body) = {
        let mut replies = replies.lock().unwrap();
        if replies.len() > 1 {
            replies.pop_front().unwrap()
        } else {
            replies[0].clone()
        }
    };
    Response::builder()
        .status(status)
        .header("content-type", "application/json")
        .header("location", "/elsewhere")
        .body(Full::new(Bytes::from(body)))
        .unwrap()
}

/// A running token refresher with its files in a directory of its own.
pub struct Refresher {
    child: Child,
    pub dir: PathBuf,
    logs: Arc<Mutex<Vec<String>>>,
    /// They fill `logs`, each until its stream ends.
    readers: Vec<JoinHandle<()>>,
}

pub fn test_dir(name: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR"))
        .join("token-refresher")
        .join(name);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("shared")).unwrap();
    dir
}

pub fn config(dir: &Path, url: &str) -> String {
    format!(
        r#"identity_token_file = "{dir}/token"
credential_file = "{dir}/shared/credential"

[exchange]
url = "{url}"
federation_rule_id = "{RULE}"
organization_id = "{ORGANIZATION}"
service_account_id = "{SERVICE_ACCOUNT}"
"#,
        dir = dir.display()
    )
}

pub fn command(dir: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_token-refresher"));
    command
        .arg("--config")
        .arg(dir.join("config.toml"))
        .stdin(Stdio::null());
    command
}

impl Refresher {
    /// Starts it against the endpoint at `url`, with `identity` in its identity token file.
    pub fn start(name: &str, url: &str, identity: Option<&str>) -> Self {
        let dir = test_dir(name);
        std::fs::write(dir.join("config.toml"), config(&dir, url)).unwrap();
        if let Some(identity) = identity {
            std::fs::write(dir.join("token"), identity).unwrap();
        }
        let mut child = command(&dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let logs = Arc::new(Mutex::new(Vec::new()));
        let mut readers = Vec::new();
        for stream in [
            Box::new(child.stderr.take().unwrap()) as Box<dyn std::io::Read + Send>,
            Box::new(child.stdout.take().unwrap()),
        ] {
            let logs = Arc::clone(&logs);
            readers.push(std::thread::spawn(move || {
                for line in BufReader::new(stream).lines().map_while(Result::ok) {
                    logs.lock().unwrap().push(line);
                }
            }));
        }
        Self {
            child,
            dir,
            logs,
            readers,
        }
    }

    /// The kubelet's rotation: a new identity token in the same place.
    pub fn rotate_identity(&self, identity: &str) {
        let fresh = self.dir.join("token.new");
        std::fs::write(&fresh, identity).unwrap();
        std::fs::rename(fresh, self.dir.join("token")).unwrap();
    }

    pub fn credential_path(&self) -> PathBuf {
        self.dir.join("shared").join("credential")
    }

    pub fn credential(&self) -> Option<String> {
        std::fs::read_to_string(self.credential_path()).ok()
    }

    pub fn logs(&self) -> Vec<String> {
        self.logs.lock().unwrap().clone()
    }

    pub fn events(&self, event: &str) -> Vec<Value> {
        self.logs()
            .iter()
            .map(|line| serde_json::from_str::<Value>(line).expect("every line is JSON"))
            .filter(|value| value["event"] == event)
            .collect()
    }

    pub fn is_running(&mut self) -> bool {
        self.child.try_wait().unwrap().is_none()
    }

    /// Sends SIGTERM and waits for the process to exit. `logs` then holds all that it wrote.
    pub fn terminate(&mut self) -> ExitStatus {
        let pid = self.child.id().to_string();
        // The shell's own `kill`: a box has no program of that name (docs/own-repository.md).
        let kill = ["-c", "kill -TERM \"$0\"", &pid];
        assert!(Command::new("sh").args(kill).status().unwrap().success());
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if let Some(status) = self.child.try_wait().unwrap() {
                // The process has exited, but a reader may not have taken its last line yet.
                for reader in self.readers.drain(..) {
                    reader.join().unwrap();
                }
                return status;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("the token refresher did not stop on SIGTERM");
    }
}

impl Drop for Refresher {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Waits up to 15 seconds for `what`; three retries of the refresher fit in.
pub async fn until(what: &str, mut holds: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(15);
    while !holds() {
        assert!(Instant::now() < deadline, "timed out: {what}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}
