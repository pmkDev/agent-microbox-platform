//! Token counts from a response as it streams past, without keeping the body.
//!
//! Each scanner sees every byte once and keeps at most one small fragment: the current
//! line of a `message_start` or `message_delta` event, or the top-level `usage` object or
//! `model` string of a JSON message. Everything else is dropped as soon as it has been
//! looked at.

use serde_json::Value;

/// The longest SSE line or `usage` object kept for parsing; longer ones are not counted.
const MAX_FRAGMENT: usize = 16 * 1024;
/// The longest model name logged; a longer one, or one that is not printable ASCII, is
/// logged as `null`.
const MAX_MODEL: usize = 64;

/// Token counts and the model, as the upstream reported them. The cache counts are billed
/// apart from `input_tokens` (docs/ci-evidence.md prices them), so they are kept too.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Counts {
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
    pub cache_creation_input_tokens: Option<u64>,
    pub cache_read_input_tokens: Option<u64>,
    pub model: Option<String>,
}

impl Counts {
    fn update(&mut self, usage: &Value) {
        for (key, count) in [
            ("input_tokens", &mut self.input_tokens),
            ("output_tokens", &mut self.output_tokens),
            (
                "cache_creation_input_tokens",
                &mut self.cache_creation_input_tokens,
            ),
            ("cache_read_input_tokens", &mut self.cache_read_input_tokens),
        ] {
            if let Some(value) = usage.get(key).and_then(Value::as_u64) {
                *count = Some(value);
            }
        }
    }

    fn set_model(&mut self, model: &str) {
        if model.len() <= MAX_MODEL && model.bytes().all(|b| b.is_ascii_graphic()) {
            self.model = Some(model.to_owned());
        }
    }
}

/// A scanner for one response body.
pub enum Usage {
    /// A `text/event-stream` of Messages API events.
    Sse(SseUsage),
    /// A JSON Messages API message.
    Json(JsonUsage),
    /// A `count_tokens` answer, `{"input_tokens": n}`: small and without content, so it
    /// is kept whole (up to the fragment limit) and read at the end.
    CountTokens(Vec<u8>),
    /// Nothing to count: an error, or an unknown content type.
    None,
}

impl Usage {
    /// The scanner for a response to `path` with `status` and `content_type`.
    pub fn for_response(path: &str, status: u16, content_type: &str) -> Self {
        if status != 200 {
            Self::None
        } else if path == amp_hop::messages::COUNT_TOKENS {
            Self::CountTokens(Vec::new())
        } else if content_type.starts_with("text/event-stream") {
            Self::Sse(SseUsage::default())
        } else if content_type.starts_with("application/json") {
            Self::Json(JsonUsage::default())
        } else {
            Self::None
        }
    }

    pub fn feed(&mut self, data: &[u8]) {
        match self {
            Self::Sse(scanner) => data.iter().for_each(|&byte| scanner.byte(byte)),
            Self::Json(scanner) => data.iter().for_each(|&byte| scanner.byte(byte)),
            Self::CountTokens(body) => {
                let room = (MAX_FRAGMENT + 1).saturating_sub(body.len());
                body.extend_from_slice(&data[..data.len().min(room)]);
            }
            Self::None => {}
        }
    }

    pub fn counts(&self) -> Counts {
        match self {
            Self::Sse(scanner) => scanner.counts.clone(),
            Self::Json(scanner) => scanner.counts.clone(),
            Self::CountTokens(body) => {
                let mut counts = Counts::default();
                if body.len() <= MAX_FRAGMENT
                    && let Ok(answer) = serde_json::from_slice::<Value>(body)
                {
                    counts.input_tokens = answer.get("input_tokens").and_then(Value::as_u64);
                }
                counts
            }
            Self::None => Counts::default(),
        }
    }
}

/// Reads `usage` from `message_start` (`message.usage`) and `message_delta` (`usage`), and
/// the model from `message_start` (`message.model`).
#[derive(Default)]
pub struct SseUsage {
    counts: Counts,
    /// The event named by the last `event:` line of the current event.
    event: Vec<u8>,
    line: Vec<u8>,
    /// The rest of the current line is not needed (or too long) and is skipped.
    skip: bool,
}

impl SseUsage {
    fn counted_event(&self) -> bool {
        self.event == b"message_start" || self.event == b"message_delta"
    }

    fn byte(&mut self, byte: u8) {
        if byte == b'\n' {
            if !self.skip {
                self.line_ended();
            }
            self.line.clear();
            self.skip = false;
            return;
        }
        if self.skip {
            return;
        }
        self.line.push(byte);
        let uncounted_data = self.line == b"data:" && !self.counted_event();
        if uncounted_data || self.line.len() > MAX_FRAGMENT {
            self.skip = true;
            self.line.clear();
        }
    }

    fn line_ended(&mut self) {
        let line = self.line.strip_suffix(b"\r").unwrap_or(&self.line);
        if line.is_empty() {
            self.event.clear();
        } else if let Some(name) = line.strip_prefix(b"event:") {
            self.event = name.trim_ascii().to_vec();
        } else if let Some(data) = line.strip_prefix(b"data:")
            && let Ok(event) = serde_json::from_slice::<Value>(data)
        {
            let usage = match event.get("type").and_then(Value::as_str) {
                Some("message_start") => {
                    let message = event.get("message");
                    if let Some(model) =
                        message.and_then(|m| m.get("model")).and_then(Value::as_str)
                    {
                        self.counts.set_model(model);
                    }
                    message.and_then(|m| m.get("usage"))
                }
                Some("message_delta") => event.get("usage"),
                _ => None,
            };
            if let Some(usage) = usage {
                self.counts.update(usage);
            }
        }
    }
}

/// Reads the top-level `usage` object and `model` string of a JSON message. Tracks only
/// nesting depth and string state, so a `usage` or `model` key inside content (a tool's
/// input, say) is not mistaken for the message's.
#[derive(Default)]
pub struct JsonUsage {
    counts: Counts,
    depth: u32,
    in_string: bool,
    escaped: bool,
    /// At depth 1, the next string is a key.
    expect_key: bool,
    /// Reading a top-level key; `key` holds its first bytes.
    in_key: bool,
    key: Vec<u8>,
    /// The last top-level key read was `usage` and its `:` was seen.
    usage_value_next: bool,
    /// Collecting the bytes of the top-level `usage` value.
    capture: Option<Vec<u8>>,
    /// The last top-level key read was `model` and its `:` was seen.
    model_value_next: bool,
    /// Inside the top-level `model` string: its bytes so far, without the quotes, or
    /// `None` once it cannot be logged (an escape, or too long).
    model: Option<Option<Vec<u8>>>,
}

impl JsonUsage {
    fn byte(&mut self, byte: u8) {
        if let Some(capture) = &mut self.capture
            && capture.len() < MAX_FRAGMENT
        {
            capture.push(byte);
        }
        if self.in_string {
            self.string_byte(byte);
            return;
        }
        match byte {
            b'"' => {
                self.in_string = true;
                if self.depth == 1 && self.expect_key {
                    self.in_key = true;
                    self.key.clear();
                } else if self.depth == 1 && self.model_value_next {
                    self.model = Some(Some(Vec::new()));
                }
                self.model_value_next = false;
            }
            b'{' | b'[' => {
                if self.depth == 1 && self.usage_value_next && byte == b'{' {
                    self.capture = Some(vec![byte]);
                }
                self.usage_value_next = false;
                self.model_value_next = false;
                self.depth += 1;
                self.expect_key = self.depth == 1 && byte == b'{';
            }
            b'}' | b']' => {
                self.depth = self.depth.saturating_sub(1);
                if self.depth == 1
                    && let Some(capture) = self.capture.take()
                    && let Ok(usage) = serde_json::from_slice::<Value>(&capture)
                {
                    self.counts.update(&usage);
                }
            }
            b',' if self.depth == 1 => self.expect_key = true,
            b':' if self.depth == 1 => {
                self.usage_value_next = self.key == b"usage";
                self.model_value_next = self.key == b"model";
                self.key.clear();
            }
            byte if byte.is_ascii_whitespace() => {}
            _ => {
                self.usage_value_next = false;
                self.model_value_next = false;
            }
        }
    }

    fn string_byte(&mut self, byte: u8) {
        if self.escaped {
            self.escaped = false;
        } else if byte == b'\\' {
            self.escaped = true;
        } else if byte == b'"' {
            self.in_string = false;
            if self.in_key {
                self.in_key = false;
                self.expect_key = false;
            }
            if let Some(Some(model)) = self.model.take()
                && let Ok(model) = std::str::from_utf8(&model)
            {
                self.counts.set_model(model);
            }
            return;
        }
        if let Some(capture) = &mut self.model {
            // A model name with an escape, or longer than any real one, is not logged, and
            // nothing more of it is kept.
            match capture {
                Some(model) if byte != b'\\' && model.len() < MAX_MODEL => model.push(byte),
                _ => *capture = None,
            }
        }
        if self.in_key && self.key.len() <= b"usage".len() {
            self.key.push(byte);
        }
    }
}
