//! Log lines: one JSON object per line on stderr.
//!
//! Only this module writes log lines, and its callers pass only fixed event names,
//! request metadata (method, path, status, latency, upstream, run id), token counts and the
//! PII service's count of detected values. Headers and bodies never reach it.

use std::io::Write;

use serde_json::{Map, Value};

/// Writes one log line: `{"event": <event>, ...fields}`.
pub fn event(event: &str, fields: impl IntoIterator<Item = (&'static str, Value)>) {
    let mut line = Map::new();
    line.insert("event".into(), Value::from(event));
    for (name, value) in fields {
        line.insert(name.into(), value);
    }
    let mut text = Value::Object(line).to_string();
    text.push('\n');
    // A lost log line must not take down the hop, so a failed write is ignored.
    let _ = std::io::stderr().lock().write_all(text.as_bytes());
}
