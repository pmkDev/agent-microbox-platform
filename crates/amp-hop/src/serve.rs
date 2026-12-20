//! How a hop runs: its exit codes, how it fails at start, and the loop that accepts
//! connections until SIGTERM or SIGINT.

use std::convert::Infallible;
use std::future::Future;
use std::net::SocketAddr;
use std::process::ExitCode;
use std::sync::Arc;

use hyper::body::Incoming;
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper::{Request, Response};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::net::{TcpListener, TcpStream};
use tokio::signal::unix::{SignalKind, signal};

use crate::log;
use crate::messages::HopBody;

/// Stopped by SIGTERM or SIGINT.
pub const EXIT_STOPPED: u8 = 0;
/// Could not start: listen address unavailable, no TLS roots, signal handlers.
pub const EXIT_START_FAILED: u8 = 1;
/// Invalid command line, configuration or credential file (for the forwarder also run id,
/// certificate or key).
pub const EXIT_INVALID: u8 = 2;

/// Logs `{"event": <event>, "reason": <reason>}` and returns exit code `code`.
pub fn fail(code: u8, event: &str, reason: &str) -> ExitCode {
    log::event(event, [("reason", reason.into())]);
    ExitCode::from(code)
}

/// A hop's request handler.
pub trait Hop: Send + Sync + 'static {
    fn handle(
        self: Arc<Self>,
        request: Request<Incoming>,
    ) -> impl Future<Output = Response<HopBody>> + Send;
}

/// Serves HTTP/1.1 on `io` with `hop` until the connection ends. A connection that fails
/// (the caller went away, say) ends only itself.
pub async fn http1<H, I>(io: I, hop: Arc<H>)
where
    H: Hop,
    I: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let service = service_fn(move |request| {
        let hop = Arc::clone(&hop);
        async move { Ok::<_, Infallible>(hop.handle(request).await) }
    });
    let _ = http1::Builder::new()
        .serve_connection(TokioIo::new(io), service)
        .await;
}

/// Listens on `listen`, logs `listening` with `addr` and `fields`, and runs `connection`
/// on its own task for every accepted connection until SIGTERM or SIGINT; then logs
/// `stopped`. Exits with [`EXIT_START_FAILED`] if it cannot listen or install the signal
/// handlers, with [`EXIT_STOPPED`] when stopped.
pub async fn serve<C, F>(
    listen: SocketAddr,
    fields: impl IntoIterator<Item = (&'static str, Value)>,
    connection: C,
) -> ExitCode
where
    C: Fn(TcpStream) -> F,
    F: Future<Output = ()> + Send + 'static,
{
    let listener = match TcpListener::bind(listen).await {
        Ok(listener) => listener,
        Err(error) => return fail(EXIT_START_FAILED, "start_failed", &error.to_string()),
    };
    let (Ok(mut terminate), Ok(mut interrupt)) = (
        signal(SignalKind::terminate()),
        signal(SignalKind::interrupt()),
    ) else {
        return fail(
            EXIT_START_FAILED,
            "start_failed",
            "cannot install signal handlers",
        );
    };
    let addr = listener
        .local_addr()
        .map(|a| a.to_string())
        .unwrap_or_default();
    log::event(
        "listening",
        std::iter::once(("addr", addr.into())).chain(fields),
    );
    loop {
        tokio::select! {
            accepted = listener.accept() => {
                let Ok((stream, _)) = accepted else { continue };
                tokio::spawn(connection(stream));
            }
            _ = terminate.recv() => break,
            _ = interrupt.recv() => break,
        }
    }
    log::event("stopped", []);
    ExitCode::from(EXIT_STOPPED)
}
