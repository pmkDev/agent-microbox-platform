//! A forwarded request's log line, and the response body that writes it when the body
//! ends or the caller goes away.

use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Instant;

use hyper::body::{Body, Bytes, Frame, Incoming, SizeHint};
use hyper::{Method, StatusCode};
use serde_json::Value;

use crate::log;
use crate::messages::elapsed_ms;

/// What a hop reads from a response body as it passes, for the request's log line.
pub trait Observe: Send + Unpin + 'static {
    /// Sees every data frame once, in order.
    fn feed(&mut self, data: &[u8]);
    /// The fields it adds to the log line.
    fn fields(&self) -> Vec<(&'static str, Value)>;
}

/// Reads nothing and adds nothing.
impl Observe for () {
    fn feed(&mut self, _: &[u8]) {}

    fn fields(&self) -> Vec<(&'static str, Value)> {
        Vec::new()
    }
}

/// What one forwarded request's `request` log line says: `method`, `path`, `status`,
/// `latency_ms`, `upstream`, then the hop's own fields and what its observer read.
pub struct Summary {
    pub method: Method,
    pub path: String,
    /// The name of where the request went, e.g. `mock` or `pii-service`.
    pub upstream: String,
    pub started: Instant,
    /// Fields the hop adds to every line, e.g. the run id.
    pub fields: Vec<(&'static str, Value)>,
}

impl Summary {
    pub fn log(&self, status: StatusCode, observed: &impl Observe) {
        let line: Vec<(&'static str, Value)> = [
            ("method", self.method.as_str().into()),
            ("path", self.path.as_str().into()),
            ("status", status.as_u16().into()),
            ("latency_ms", elapsed_ms(self.started).into()),
            ("upstream", self.upstream.as_str().into()),
        ]
        .into_iter()
        .chain(self.fields.iter().cloned())
        .chain(observed.fields())
        .collect();
        log::event("request", line);
    }
}

/// The upstream's response body, passed through frame by frame as it arrives. Its
/// observer sees every data frame on the way, and the request's log line is written when
/// the body ends or the caller goes away.
pub struct Observed<O: Observe> {
    inner: Incoming,
    observer: O,
    status: StatusCode,
    summary: Option<Summary>,
}

impl<O: Observe> Observed<O> {
    pub fn new(inner: Incoming, observer: O, status: StatusCode, summary: Summary) -> Self {
        Self {
            inner,
            observer,
            status,
            summary: Some(summary),
        }
    }
}

impl<O: Observe> Body for Observed<O> {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, hyper::Error>>> {
        let this = self.get_mut();
        let frame = Pin::new(&mut this.inner).poll_frame(cx);
        if let Poll::Ready(Some(Ok(frame))) = &frame
            && let Some(data) = frame.data_ref()
        {
            this.observer.feed(data);
        }
        frame
    }

    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

impl<O: Observe> Drop for Observed<O> {
    fn drop(&mut self) {
        if let Some(summary) = self.summary.take() {
            summary.log(self.status, &self.observer);
        }
    }
}
