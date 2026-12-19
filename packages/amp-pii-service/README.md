# amp-pii-service

The PII service ([ADR-0002](../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)): it pseudonymizes Messages API requests before they reach the key proxy and re-identifies the answers. The pseudonym mapping never leaves it.

```sh
amp-pii-models install /opt/amp/spacy-models        # once, at image build
amp-pii-service --upstream http://key-proxy:8080 \
  --forwarder-account system:serviceaccount:amp-runs:forwarder \
  --rag-agent-account system:serviceaccount:amp:rag-agent \
  --redis-url redis://pii-redis:6379/0
```

## Behaviour

`POST /v1/messages` and `POST /v1/messages/count_tokens`, query string included. Every other path gets a Messages API `404 not_found_error`. For each call, in this order:

1. **Authentication.** `Authorization: Bearer <service-account token>`. The token is checked with the Kubernetes TokenReview API for the audience `amp-pii-service` (`--audience`), and its user must be one of the configured forwarder or RAG agent service accounts. Anything else gets `401 authentication_error` and nothing is forwarded.
2. **Session.** A forwarder names its run with `X-Run-Id`; the RAG agent names its chat session with `X-Amp-Session`. Missing or malformed (not 1-128 characters of `[A-Za-z0-9._:-]`) gets `400`. The mapping is keyed by caller kind, caller identity and session id, so no caller can reach another caller's mapping.
3. **Limits.** Token buckets per key (the caller's identity), per session and per visitor (`X-Amp-Visitor`, honoured only from the RAG agent). A hit gets `429 rate_limit_error` with `retry-after`. Defaults: key 10/s burst 100, session 2/s burst 30, visitor 0.2/s burst 10 (`--limit-key PER_SECOND:BURST`, ...). Buckets are per replica.
4. **Streaming.** `stream: true` gets `501 api_error` for now. Streaming re-identification is the next ticket.
5. **Pseudonymization.** PII is detected in the system prompt, every text block, tool results, tool-call inputs (every string, at any depth) and documents with a plain text source, and replaced with the session's pseudonyms. Every value the session already knows is also replaced wherever else it occurs as a whole word, so a name found once is caught later where the detector alone would miss it. Image blocks pass unscanned (no OCR). Thinking blocks pass unchanged in both directions, because the API checks their signature; a pseudonym in a thinking block stays a pseudonym. Any other content block, and a document without a plain text source, gets `400 invalid_request_error` and is not forwarded.
6. **Forwarding.** Only `anthropic-version`, `anthropic-beta`, `accept`, `user-agent` and `content-type` go to the upstream. The caller's token and the session headers do not. An unreachable upstream gets `502 api_error`.
7. **Re-identification.** In the JSON answer, every pseudonym the session knows is replaced by its value in text blocks, tool-call inputs and an error's message. The status passes through, with `request-id`, `retry-after`, `cache-control` and `anthropic-ratelimit-*`.

## Pseudonyms

`[[<ENTITY_TYPE>_<tag>]]`, for example `[[PERSON_k7m2qx]]`. The tag is six random characters from `23456789abcdefghjkmnpqrstuvwxyz`, drawn per session: the same value keeps its pseudonym within a session and gets a different one in every other session.

Why this format:
- The entity type tells the model what stands there, so it can still write "Dear [[PERSON_k7m2qx]]".
- It is ASCII with no `"`, `\`, `<`, `>` or `&`, so it reads the same in plain text and inside a JSON string, whatever the encoder escapes. That matters for streamed tool-call JSON (`input_json_delta`).
- It always starts with `[[` and is at most `pseudonyms.MAX_LENGTH` (43) characters long. A streaming re-identifier only holds back a suffix that starts with `[` and still matches `pseudonyms.PATTERN`, and releases it as soon as it cannot become one.
- `[[UPPER_lower6]]` is unlikely in real text. If a request contains a string of this shape that the session knows, it is re-identified in the answer. It can only reveal a value of the same session, which belongs to the same caller.

## Mapping

Redis (`--store redis`, the default), inside the service's network boundary. A session is two hashes, `amp:pii:<sha256 of the session>:fwd` and `:rev`, written in a WATCH/MULTI transaction so concurrent requests agree on pseudonyms. The TTL (`--ttl-seconds`, default 24 h) is renewed on every use; a session idle for longer is forgotten. `--store memory` keeps one replica's mapping in process memory, for development. The mapping is never logged and never returned.

## Detection

Presidio's analyzer with spaCy, one model per language:

| Language | Model | Size | License |
|---|---|---|---|
| English | `en_core_web_lg` 3.8.0 | 400 MB | MIT |
| German | `de_core_news_md` 3.8.0 | 44 MB | MIT |

Each text is analysed in one language, guessed from spaCy's own stop-word lists (English wins ties). Analysing every text in both languages doubles the false positives.

The models are chosen by a sample of the core conformance texts and invented PII. `en_core_web_sm` tags "Trigger" as a person ("Trigger a permission error."). `en_core_web_md` misses "Priya Raman". `de_core_news_lg` is 13 times the size of `md`, with no misses on the German sample. The detector eval (spec user story 34) measures recall and precision per entity type and language, and is where this choice should be revisited.

Entities pseudonymized by default: `PERSON`, `EMAIL_ADDRESS`, `PHONE_NUMBER`, `IBAN_CODE`, `CREDIT_CARD`, `IP_ADDRESS`. Left out on purpose: `LOCATION` (city names are rarely identifying alone, and the models tag "Testville" or "Sunny" as places), `ORGANIZATION`, `DATE_TIME`, `NRP` and `URL` (prompts and code are full of them). A false positive costs little: it is re-identified in the answer.

The recognizers are built explicitly. Presidio's e-mail recognizer normally downloads the public suffix list through `tldextract`; here it uses the bundled snapshot, so the service never reaches the network except for its upstream, Redis and the API server.

### Model pins

The models are plain-text pins in [`src/amp_pii_service/spacy-models.env`](src/amp_pii_service/spacy-models.env), not Python dependencies: `pip-audit --require-hashes` cannot audit URL wheels. `amp-pii-models install DIR` downloads each wheel from the GitHub release of `explosion/spacy-models`, refuses it unless its SHA-256 matches the pin, and unpacks the model to `DIR/<name>-<version>`. Renovate proposes version bumps; the SHA-256 must be updated by hand in the same PR, or the install fails.

## Logs and metrics

Logs go to stderr as JSON lines through `amp_common.logs` (credentials redacted by `amp_common.redact`). One `request` line per call: method, path, status, latency, caller kind, a digest of the session, the run id for forwarders, the upstream status, the limit hit, and detection counts per entity type. Never headers, bodies, values or exception messages.

Metrics on `--metrics-port` (default 9090), in their own registry:

| Metric | Labels |
|---|---|
| `amp_pii_detections_total` | `entity_type`, `language` |
| `amp_pii_refusals_total` | `reason`: `unauthenticated`, `no_session`, `limit_key`, `limit_session`, `limit_visitor`, `streaming`, `unsupported_content` |

## Tests

`uv run pytest packages/amp-pii-service` (T1). The `detector` fixture installs the pinned models into `AMP_SPACY_MODELS_DIR` or `~/.cache/amp-pii-service/spacy-models` on first use, so the first run downloads about 450 MB from GitHub. Every test uses the deployed detector.

- `test_conformance.py`: the hop conformance suite (non-streaming cases) through PII service -> key proxy (the Rust binary, built with cargo) -> mock model.
- `test_pseudonymization.py`: planted PII never reaches the upstream (read from what the mock received), the response is re-identified, pseudonyms are stable per session and differ across sessions, the TTL, refused content.
- `test_access.py`: `401` for unauthenticated callers, sessions, limits per key, session and visitor, logs without PII or tokens, detection counters.
- `test_mapping_store.py`: the store contract for the in-memory and the Redis store (against fakeredis).
- `test_token_review.py`: the TokenReview verifier against a fake API server.

The HTTP framework is Starlette, like the other AMP services, not FastAPI as the spec's component list says: the service proxies arbitrary Messages API JSON and needs no request models.
