# amp-pii-service

The PII service ([ADR-0002](../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)): it pseudonymizes Messages API requests before they reach the key proxy and re-identifies the answers. The pseudonym mapping never leaves it.

```sh
amp-pii-models install /opt/amp/spacy-models        # once, at image build
amp-pii-service --upstream http://key-proxy:8080 \
  --forwarder-account system:serviceaccount:amp-runs:forwarder \
  --rag-agent-account system:serviceaccount:amp:rag-agent \
  --sandbox-service-account system:serviceaccount:amp:amp-sandbox-service \
  --redis-url redis://pii-redis:6379/0 \
  --stream-mode true-streaming                        # the default; or buffered
```

## Behaviour

`POST /v1/messages` and `POST /v1/messages/count_tokens`, query string included, plus `POST /amp/v1/pseudonymize` for the RAG agent's traces ([below](#texts-for-the-rag-agents-traces)) and, for the [run log](#the-run-log), `POST /amp/v1/process-records` for the forwarders and `POST /amp/v1/run-log` for the sandbox service. A body above 32 MiB gets `413 request_too_large`. Every other path gets a Messages API `404 not_found_error`. For each call, in this order:

1. **Authentication.** `Authorization: Bearer <service-account token>`. The token is checked with the Kubernetes TokenReview API for the audience `amp-pii-service` (`--audience`), and its user must be one of the configured forwarder, RAG agent or sandbox service accounts; the last may only read run logs. Anything else gets `401 authentication_error` and nothing is forwarded. A container backend's Worker has no service account: `--worker-token-env NAME` admits it by a token (at least 32 characters) read from the environment variable `NAME`, never from the command line, and compared in constant time. In the live demo on Cloudflare Containers, with no Kubernetes, it is the only caller and calls as the RAG agent does ([below](#the-live-demo)). In local lite mode it joins the service accounts with `--worker-kind forwarder`: the Worker under `wrangler dev` calls as a run's forwarder does (`X-Run-Id`, no `/amp/v1/pseudonymize`), as principal `lite-mode-worker`, with the token `./setup` generated in Secret `amp/amp-pii-worker-token` ([ADR-0014](../../docs/adr/0014-lite-mode-worker-calls-the-pii-service.md)).
2. **Session.** A forwarder names its run with `X-Run-Id`; the RAG agent names its chat session with `X-Amp-Session`. Missing or malformed (not 1-128 characters of `[A-Za-z0-9._:-]`) gets `400`. The mapping is keyed by caller kind, caller identity and session id, so no caller can reach another caller's mapping.
3. **Limits.** Token buckets per key (the caller's identity), per session and per visitor (`X-Amp-Visitor`, honoured only from the RAG agent). A hit gets `429 rate_limit_error` with `retry-after`. Defaults: key 10/s burst 100, session 2/s burst 30, visitor 0.2/s burst 10 (`--limit-key PER_SECOND:BURST`, ...). Buckets are per replica.
4. **Pseudonymization.** PII is detected in the system prompt, every text block, tool results, tool-call inputs (every string, at any depth) and documents with a plain text source, and replaced with the session's pseudonyms. Every value the session already knows is also replaced wherever else it occurs as a whole word, so a name found once is caught later where the detector alone would miss it. Thinking blocks pass unchanged in both directions: they are model output being replayed, and the API checks their signature; a pseudonym in a thinking block stays a pseudonym. Any other content block gets `400 invalid_request_error` (Anthropic's error shape) and is not forwarded. That includes, by default, **media the service cannot scan**: image blocks (there is no OCR) and documents without a plain text source (PDF, base64, URL), wherever they occur, inside tool results too. `--allow-unscanned-media` (off by default; the chart's `allowUnscannedMedia`) passes them to the upstream unchanged and unscanned instead, and the service logs an `unscanned_media_allowed` warning at startup: personal data in an image or PDF then reaches the model provider.
5. **Forwarding.** Only `anthropic-version`, `anthropic-beta`, `accept`, `user-agent` and `content-type` go to the upstream. The caller's token and the session headers do not. An unreachable upstream gets `502 api_error`.
6. **Re-identification.** In the JSON answer, every pseudonym the session knows is replaced by its value in text blocks, tool-call inputs and an error's message. The status passes through, with `request-id`, `retry-after`, `cache-control` and `anthropic-ratelimit-*`. A forwarder's answer also carries `x-amp-pii-detections`: how many PII values were detected in its request, a count and nothing else. The forwarder logs it and removes it, and the run's PII detection rate, a drift signal, is computed from those log lines ([microVM backend](../../docs/microvm-backend.md)). Only an answer from the upstream carries it, not the service's own errors. A streamed answer (`200` with `text/event-stream`) is re-identified as described under [Streaming](#streaming); any other answer to a `stream: true` request (an error) is JSON and handled as above.

## The live demo

On Cloudflare Containers ([docs/live-demo.md](../../docs/live-demo.md)) the demo's Worker starts this image with `--worker-token-env AMP_PII_WORKER_TOKEN` (a random token it made for this container start), `--upstream https://api.anthropic.com --upstream-ca-file /etc/cloudflare/certs/cloudflare-containers-ca.crt` (Cloudflare intercepts the upstream call, re-signs it with its Containers CA and hands it to the Worker's model handler, the only holder of the demo key; that CA is the only one trusted for the upstream, and the service does not start without the file), `--store memory --ttl-seconds 120` (one container; a visitor's mapping expires two idle minutes after the run and is dropped by the next request, or with the container's memory when it sleeps after five idle minutes) and `--host 0.0.0.0`. The Worker uses one session per visitor run: `/amp/v1/pseudonymize` for what the model saw and the entity counts, then `/v1/messages`. `tests/test_live_demo.py` checks this configuration and that no visitor text reaches the log.

## Texts for the RAG agent's traces

`POST /amp/v1/pseudonymize` (not a Messages API path) returns texts the way the model saw them: `{"texts": ["...", ...]}` (at most 64 strings of at most 100,000 characters) in, `{"texts": [...], "counts": {"PERSON": 2, ...}}` out, the texts pseudonymized with the session's pseudonyms and the pseudonyms counted per entity type. The RAG agent sends its question, answer and quotes here in the same session as its model call and traces only what comes back, because it never sees what the model saw. Steps 1 to 3 above apply (authentication, session, limits); only the RAG agent may use it (a forwarder gets `403 permission_error`). Nothing goes to the upstream. The detections count in `amp_pii_detections_total` as for a model call.

## The run log

The service records what a run's model traffic says, for the [run log](../../docs/run-interface.md#the-run-log) and for Langfuse ([ADR-0017](../../docs/adr/0017-run-log-from-the-model-traffic.md)). It records `/v1/messages` of forwarders only, never the RAG agent's calls.

- **What becomes an entry.** Tool calls, messages and thinking of the model come from its answer, tool results and user messages from the request. An agent sends the whole conversation each time, so the service keeps a fingerprint of everything it has recorded and adds only what is new. What a request says the model said, and the model did not say, becomes `altered_history`.
- **It is recorded or not sent.** A request is recorded before it goes on; one that fails is still new when it is sent again.
- **It has a size.** A call reserves the room for its entries, and 512 KiB for the answer, before it is made. Without room nothing is forwarded: `503 overloaded_error` while the run has 16 MiB waiting or reserved, or all runs together 192 MiB; `403 permission_error` when the run has stored 64 MiB; `413 request_too_large` for a request that needs more than 16 MiB. An entry counts 200 bytes more than its text. In an answer that streams already, an `error` event ends it. The refusal is in the log (`model_error`), unless the log was full before the call.
- **Open requests.** The calls of a session that are open may have sent 64 MiB together, because the service holds them in memory; a further one gets `503 overloaded_error`. This holds for every caller.
- **Programs.** `POST /amp/v1/process-records` takes a batch of the box's process recorder ([agent-microbox's protocol](https://github.com/pmkDev/agent-microbox/blob/main/docs/process-recorder.md)) from a run's forwarder, which has checked the recorder's key. The answer is `204` once all of it is stored. A batch that comes again adds nothing; a number that is missing and a loss that the recorder reports become a `gap`. It is `400` for what is no such batch, `413` above 16 MiB, `503` while there is no room and `403` when there never will be: no program is left out in silence. Its entries share the room of the run's others. No rate limit applies, because the box waits for each answer. What is in a batch goes into the run log only: not into a log line, not to the key proxy, not to Langfuse, and it is not pseudonymized.
- **Reading it.** `POST /amp/v1/run-log` with `{"run_id": "...", "stream": null, "after": 0}` answers `{"stream", "after", "entries", "open_calls", "recording"}`: up to 4 MiB of the entries after the first `after`. Asking with a higher `after` drops those before it. `stream` names one unbroken record; when the answer's differs from the one asked for, the old record is lost. `open_calls` is the number of model calls still running. `recording` is that of the programs: `none` before the first report, `open`, and `ended` after the recorder's last one. With `"done": true` the run is forgotten: its log is complete. Only the sandbox service may ask; everyone else gets `403 permission_error`, and it gets that everywhere else.
- **Where it is.** In the mapping's store, as `amp:run-log:<sha256 of the run id>:meta`, `:entries` and `:said`, until the run is done or for an hour after its last use, and its digest in `amp:run-log:runs`. Every change is one Lua script, so it happens whole or not at all; reading and forgetting also work when Redis is full.
- **Langfuse.** With `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL` set, every run is one trace named `run`, its session the run id, with an observation `model-call` for each call: the request as the model got it and the answer before it is re-identified. The code that sends it is never handed the clear form. What the box put where nobody scans it, and names the model made up, are found by scanning every string once more, after the call; what an entry holds only as JSON is left out. Pseudonyms of values found only there are kept apart from the run's.
- **Keys.** Anything shaped like an Anthropic key is `[REDACTED]` in both.

## Streaming

`--stream-mode` chooses how a streamed answer is re-identified. Both modes give the client the same final message; the conformance suite runs in both.

**`true-streaming` (the default).** Events go to the client as they arrive. Each text and tool-use content block has a hold-back buffer: of what a delta brings, everything goes out at once except a suffix that starts with `[` and could still become a pseudonym (`pseudonyms.could_become_pseudonym`: a proper prefix of the pseudonym grammar, so shorter than 43 characters). That suffix waits for the next delta and is released as soon as it cannot become one. A complete pseudonym the session knows goes out as its value. What is still held at the block's end goes out in one more delta right before `content_block_stop`; a delta whose text is held back entirely is not sent.

- `text_delta`: the text is matched as it is.
- `input_json_delta`: the partial JSON is lexed across deltas, and only string values are matched (object keys stay, as in JSON answers), on their decoded characters: an escape sequence such as `\u005b` neither hides a pseudonym nor is cut in half. The value goes in JSON-escaped (`"`, `\`, control characters), so the partial JSON stays valid.
- Everything else passes unchanged and in place: `message_start`, `ping`, `content_block_start` and `content_block_stop`, `message_delta` with its usage, thinking and signature deltas. An `error` event's message is re-identified.

**`buffered`.** The whole stream is read first. The final message is re-identified like a JSON answer, then the events are replayed with each text or tool-use block's deltas replaced by one delta that carries its whole content. The client sees nothing until the upstream has finished.

If the upstream's stream breaks off, the status is already sent; the stream ends with an `error` event of type `api_error`.

## Pseudonyms

`[[<ENTITY_TYPE>_<tag>]]`, for example `[[PERSON_k7m2qx]]`. The tag is six random characters from `23456789abcdefghjkmnpqrstuvwxyz`, drawn per session: the same value keeps its pseudonym within a session and gets a different one in every other session.

Why this format:
- The entity type tells the model what stands there, so it can still write "Dear [[PERSON_k7m2qx]]".
- It is ASCII with no `"`, `\`, `<`, `>` or `&`, so it reads the same in plain text and inside a JSON string, whatever the encoder escapes. That matters for streamed tool-call JSON (`input_json_delta`).
- It always starts with `[[` and is at most `pseudonyms.MAX_LENGTH` (43) characters long. A streaming re-identifier only holds back a suffix that starts with `[` and still matches `pseudonyms.PATTERN`, and releases it as soon as it cannot become one.
- `[[UPPER_lower6]]` is unlikely in real text. If a request contains a string of this shape that the session knows, it is re-identified in the answer. It can only reveal a value of the same session, which belongs to the same caller.

## Mapping

Redis (`--store redis`, the default), inside the service's network boundary. A session is two hashes, `amp:pii:<sha256 of the session>:fwd` and `:rev`, written in a WATCH/MULTI transaction so concurrent requests agree on pseudonyms. The TTL (`--ttl-seconds`, default 24 h) is renewed on every use; a session idle for longer is forgotten. A session has room for 16 MiB, some 50,000 values, so that no agent fills Redis with values it makes up; a request that needs more gets `403 permission_error`. `--redis-url` must not carry a password (in the URL's user info or as `?password=`): the service refuses to start with one, because command-line arguments show in the process list. A password, if Redis gets one, goes in a file named by `--redis-password-file`. `--store memory` keeps one replica's mapping in process memory, for development. The mapping is never logged and never returned.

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

Logs go to stderr as JSON lines through `amp_common.logs` (credentials redacted by `amp_common.redact`: any field whose name has a word such as `key`, `token`, `secret`, `password`, `credential`, `cookie` or `session`). One `request` line per call: method, path, status, latency, caller kind, a digest of the session (`session_digest`), the run id for forwarders, the upstream status, the limit hit, and detection counts per entity type. Reading a run log gets a line only when it fails, because the sandbox service asks every second. Never headers, bodies, values or exception messages.

Metrics on `--metrics-port` (default 9090), in their own registry:

| Metric | Labels |
|---|---|
| `amp_pii_detections_total` | `entity_type`, `language` |
| `amp_pii_refusals_total` | `reason`: `unauthenticated`, `no_session`, `limit_key`, `limit_session`, `limit_visitor`, `unsupported_content`, `open_requests`, `mapping_full`, `run_log_full` |

## Tests

`uv run pytest packages/amp-pii-service` (T1). The `detector` fixture installs the pinned models into `AMP_SPACY_MODELS_DIR` or `~/.cache/amp-pii-service/spacy-models` on first use, so the first run downloads about 450 MB from GitHub. Every test uses the deployed detector.

- `test_conformance.py`: the hop conformance suite, streaming cases included, through PII service -> key proxy (the Rust binary, built with cargo) -> mock model, in both stream modes.
- `test_streaming.py`: streaming re-identification through the same chain, with the mock echoing the pseudonymized request in deltas cut where the test says: a pseudonym split across two and across many single-character deltas, inside tool-call JSON with values that need escaping, brackets that are no pseudonym, the first text before the upstream finishes, error events, and the same final message in both modes over random split points.
- `test_pseudonyms.py`: which text the format lets a streaming re-identifier hold back.
- `test_pseudonymization.py`: planted PII never reaches the upstream (read from what the mock received), the response is re-identified, pseudonyms are stable per session and differ across sessions, the TTL, refused content.
- `test_access.py`: `401` for unauthenticated callers, sessions, limits per key, session and visitor, logs without PII or tokens, detection counters.
- `test_mapping_store.py`: the store contract for the in-memory and the Redis store (against fakeredis).
- `test_token_review.py`: the TokenReview verifier against a fake API server.
- `test_run_log.py`: a scripted conversation, streamed and not, gives exactly its entries; printed and invented tool calls are none; no credential; who may read; what happens at the limits.
- `test_run_log_store.py`: the store contract of the run log, in memory, against fakeredis, and against the Redis image and configuration AMP deploys, also when that is full. Needs Docker.
- `test_run_log_room.py`: two runs with 29 large calls at once leave the model path to the others, on the deployed Redis. Needs Docker.
- `test_process_records.py`: the process recorder's reports become entries once each, losses and an early end show, and only a forwarder may send them.
- `test_run_traces.py`: planted personal data is in the run log and not in what goes to Langfuse; command lines never go there.
- `test_pseudonymize_endpoint.py`: texts for traces come back with the pseudonyms the model saw in the same session, never with the planted values; only the RAG agent may ask.

The HTTP framework is Starlette, like the other AMP services, not FastAPI as the spec's component list says: the service proxies arbitrary Messages API JSON and needs no request models.
