# amp-rag-agent

The RAG agent: it answers questions about the invented corpus ([`amp-corpus`](../amp-corpus/README.md)) with citations to posting ids, and refuses when the corpus does not contain the answer. Its model calls go through the PII service only ([ADR-0002](../../docs/adr/0002-model-path-forwarder-pii-service-key-proxy.md)), and every question is traced with pseudonymized text and PII counts only.

```sh
amp-rag-agent --pii-service http://pii-service:8080 \
  --token-file /var/run/secrets/tokens/pii-service \
  --model claude-haiku-5-5 --k 5                     # the defaults
```

## `POST /ask`

```http
POST /ask
X-Amp-Visitor: <optional: the agent's own visitor limit, and passed on to the PII service's>

{"question": "Welche Stelle hat die Kennziffer 2026-3245?", "session": "chat-0001"}
```

```json
{"answer": "Data Engineer (m/w/d) bei Blauwalden Analytics GmbH in Haselbrück.",
 "citations": [{"posting_id": "de-021", "title": "Data Engineer (m/w/d)", "quote": "Kennziffer: 2026-3245"}],
 "refused": false}
```

### Who may call it

There is no login: every program that reaches the port may ask, and with [real Claude](../../docs/real-claude.md) each question costs money. A web page may not. A browser on the same machine reaches a port-forward too, and a page open in it can send requests there. So the agent refuses what only a browser sends for a page, or what only a browser can be tricked into, on every path of its port and before it looks at anything else in the request. The rules are those of the [run interface](../../docs/run-interface.md#who-may-call-it), with the agent's own host names (`amp_common.callers`):

| Header | Must be | Otherwise |
|---|---|---|
| `Origin` | absent | `403`, `from_web_page` |
| `Sec-Fetch-Site` | absent, or `none`: the user typed the address into the browser | `403`, `from_web_page` |
| `Host` | `127.0.0.1`, `localhost`, `[::1]` or, in the cluster, `amp-rag-agent`, `amp-rag-agent.amp`, `amp-rag-agent.amp.svc`, `amp-rag-agent.amp.svc.cluster.local`; each with any port or none | `403`, `unknown_host` |
| `Content-Type` | `application/json` on a `POST` that has a body, parameters allowed | `415`, `wrong_content_type` |

The refusal has the shape of the agent's other errors, with the code in `error.code` and type `permission_error` (`403`) or `invalid_request_error` (`415`). A page's WebSocket handshake gets that `403` too: no WebSocket library is installed, so the server reads the handshake as a plain `GET`. An HTTP client sends neither of the first two headers on its own, and the third comes from the address it is given. `curl -d` alone marks a body as a form: add `-H 'Content-Type: application/json'`. These rules keep web pages out, not programs.

The metrics port (`--metrics-port`) is a server of its own and does not check the caller: it asks no model, takes no input and serves counts and durations only.

The session names the chat. It is the PII service's session (`X-Amp-Session`), so pseudonyms stay stable across a chat's questions and differ between chats. A malformed request (no question, more than 2000 characters, a session that is not 1-128 characters of `[A-Za-z0-9._:-]`) gets `400 invalid_request_error` and nothing is called. Limits (`amp_common.limits`, the same middleware as the PII service's) apply per chat session and per visitor before anything is retrieved or asked: over a limit gets `429 rate_limit_error` with `retry-after`. Defaults: session 1/s burst 15, visitor 0.1/s burst 5 (`--limit-session PER_SECOND:BURST`, `--limit-visitor`), half the PII service's, because each question makes two calls to it. Buckets are per replica. A refusal of the model path is passed on with its status (`429` with `retry-after`, `400`, `413`, `529`); anything else on the model path is `502 api_error`. Every other path is `404` (to a program).

For each question:

1. **Retrieval.** The `k` best postings (below).
2. **The model call.** The system prompt holds the instructions and one text block per retrieved posting (`<posting id="...">`), so the PII service analyses each posting in its own language. The question is the only user message. The model answers by calling the `submit_answer` tool with `answer`, `citations` (`posting_id`, `quote`) and `refused`. The tool is `strict`, so Claude's input always matches the schema. `tool_choice` stays `auto`, because newer Claude models refuse forced tool use; the prompt asks for the call. A model without tool use may give the same JSON as text, also in a code fence.
3. **The citation check.** A citation holds only if its posting was among those the model was given and the quote appears in it (whitespace and case aside). Citations that do not hold are dropped. When none is left, or the model refuses, or the reply is not in the format, the agent refuses. This is the guard against an answer the corpus does not support, whatever the model claims.
4. **The trace** (below).

## Only through the PII service

`model.ModelClient` is the only module that uses the Anthropic SDK. It builds `AsyncAnthropic` with the PII service as `base_url` and the agent's service-account token as `auth_token`, both explicit, so the SDK reads no key, base URL or profile from the environment. Its OpenTelemetry spans are off (`open_telemetry=False`): in content mode they would carry the re-identified answer past the PII service. The token is read from `--token-file` on every call, so a rotated projected token is picked up. There is no option for any other URL. Tests prove it:

- `test_environment_variables_cannot_open_a_second_path_to_the_model`: with `ANTHROPIC_BASE_URL` pointing at a trap and `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_PROFILE` set, the trap receives nothing and the PII service receives the agent's token and no key.
- `test_the_anthropic_sdk_is_used_in_one_module_only_with_an_explicit_base_url`: the source constructs an SDK client only in `model.py`, always with `base_url`, `auth_token` and `open_telemetry=False`, and never names `anthropic.com`.
- `test_the_model_path_runs_through_the_pii_service_and_the_key_proxy`: agent, PII service, key proxy (the Rust binary) and a mock that answers only with the key proxy's dummy credential.

## Retrieval

`retrieval.Retriever` combines two rankings, each scaled to 0..1 over its 50 best candidates, BM25 weighted 0.7 and the embedding 0.3:

- **BM25** over the folded words of each posting (case and accents folded, a short German and English stop-word list): reference numbers, companies, towns.
- **A hashed character n-gram embedding** (`HashingEmbedder`, 1024 dimensions): every word as `<word>` and its 3-, 4- and 5-grams, hashed with BLAKE2b into a dimension and a sign, counts dampened with `log1p`, scaled to unit length. German compounds and inflections share most of their n-grams (`Softwareentwickler`, `Entwickler:in`).

The vector store is an interface (`VectorStore`: `upsert`, `nearest` by cosine similarity, `len`) with one contract suite that runs against both implementations. `InMemoryVectorStore` searches exhaustively in process memory; `PgVectorStore` (below) is the deployed one. `ingest` embeds every posting into a store; the agent does that at start, so the table always holds the corpus it serves.

### pgvector

With `AMP_RAG_PGVECTOR_DSN` set (`postgresql://user:password@host:5432/database`, optionally `?sslmode=verify-full`; in the cluster from a Kubernetes Secret), the agent keeps the posting vectors in Postgres; without it, in process memory. The DSN holds a password: errors about it never repeat it.

- **Schema**, created idempotently when the store opens, under an advisory lock so two agents starting at once do not race: `CREATE EXTENSION IF NOT EXISTS vector`, a table `rag_posting_vectors (posting_id text PRIMARY KEY, embedding vector(1024) NOT NULL)` and its index. A table of other dimensions is refused (`ValueError`), not silently mixed. Upserting a posting again replaces its vector (`ON CONFLICT DO UPDATE`).
- **Cosine distance** (`<=>`, `vector_cosine_ops`); the score is `1 - distance`, the in-memory store's dot product of unit vectors. Ties are broken by posting id in both. A query vector of zeros (a question of stop words only) has a NaN distance in pgvector, so the store ranks every posting at 0 by id, as the dot product does.
- **HNSW, not IVFFlat.** IVFFlat clusters the rows it is built on, so built on an empty table at schema creation its lists are meaningless until it is rebuilt after loading; HNSW needs no training, takes inserts as they come and has the better speed-recall trade-off. Its cost (slower builds, more memory) does not matter at this size. An HNSW scan returns at most `hnsw.ef_search` rows (default 40) and the retriever asks for 50 candidates, so the store raises `ef_search` to `k` for each query. At 200 postings, Postgres's planner scans the table sequentially anyway, which is exact; the index is for a larger corpus, where results become approximate.
- **One connection**, used by one call at a time; when Postgres drops it (a restart, an idle timeout), the call reconnects and runs again. The agent retrieves in a worker thread (`asyncio.to_thread`) so the event loop does not wait for Postgres.

The RAG eval gives the same result on both stores, question by question: `test_the_committed_dataset_gives_the_same_result_on_pgvector` (in `amp-eval`) runs the committed dataset on each and compares the retrieved postings, citations, refusals and metrics, and the metrics with the committed baseline. Vectors are `float4` in pgvector and `float` in memory; on this corpus the difference changes no ranking.

**Why no neural embedding model.** The T1 gate must run offline, deterministically and without an API key. A small multilingual model (such as `intfloat/multilingual-e5-small`, MIT) would need a download from Hugging Face, which this repository's build environment cannot reach and which would make every CI run depend on it, plus a runtime (PyTorch, or ONNX Runtime and tokenizers) that is far larger than the rest of the agent. The hashing embedding needs no file, no network and no randomness: the same text gives the same vector everywhere. It is weak on its own and honest about it. On the eval dataset (30 answerable questions, k=5):

| Retrieval | recall@5 | MRR |
|---|---|---|
| embedding alone | 0.83 | 0.76 |
| BM25 alone | 0.96 | 0.95 |
| combined (BM25 0.7), the default | 0.96 | 0.95 |

So on this corpus the embedding adds little over BM25; it misses meaning across languages (`Pflege` for `Nurse`) as BM25 does. A neural model drops in behind `Embedder` and `VectorStore` (the vectors go to pgvector either way), pinned by version and SHA-256 like the spaCy models, and the eval shows whether it earns its size.

## Traces

`tracing.Tracer` is a thin interface: a trace per question (`rag-question`) with two children, `retrieval` (posting ids and scores) and `model` (a generation: model, input and output tokens, cost, latency, ended when the model answered). The agent never hands it clear text: before tracing, it sends the question, the answer and the quotes to the PII service's `POST /amp/v1/pseudonymize` in the same session as the model call, and traces what comes back, the pseudonyms the model saw, with counts per entity type. If that fails, the trace gets no text at all (`pii_unavailable: true`). The session is named by a digest, never by its id.

- `test_traces_hold_no_clear_text_pii`: a question with a planted name, e-mail address and phone number, a model that answers with the pseudonyms it saw and quotes a posting's e-mail line. The user gets the values back; the trace holds none of them, none of the retrieved postings' values the model saw only as pseudonyms, and the pseudonyms and counts instead.
- `test_langfuse_gets_one_trace_with_pseudonyms_only`: the same through `LangfuseTracer`, reading the spans as they would leave for Langfuse (an in-memory exporter in place of the OTLP one), with a global tracer provider and `ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE=content` set: no clear text in any span, and no span of the Anthropic SDK anywhere.

`LangfuseTracer` uses the Langfuse Python SDK on a tracer provider of its own (never the global one) and exports only the SDK's own spans (`should_export_span=is_langfuse_span`). Langfuse's default filter would also export spans with `gen_ai.*` attributes from other libraries, which is how clear text could reach it. It is configured by `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL`; without them the agent traces nothing.

Cost uses the list price per million tokens (`agent.PRICES`): Claude Haiku 5.5 at $0.10 input and $0.50 output. On the mock model, which reports the requested model, the cost is what Claude would have cost.

## Dependencies

| Package | Version | License | Why |
|---|---|---|---|
| `anthropic` | 2.21.0 | Apache-2.0 | The Messages API client. Pinned exactly: the SDK's credential resolution is part of the "only through the PII service" property, so a change is reviewed. Brings `jiter`, `docstring-parser`, `sniffio`, `opentelemetry-api`; `httpx2`, `pydantic`, `anyio` were in the lock already. |
| `langfuse` | 5.3.0 | MIT | Traces to Langfuse, as the spec asks. Pinned exactly: what it exports and how it filters spans is part of the "no clear text in traces" property. Brings `backoff`, `wrapt`, `protobuf`, `googleapis-common-protos` and the OpenTelemetry exporter packages (all Apache-2.0, except `protobuf` BSD-3-Clause, `backoff` MIT, `wrapt` BSD-2-Clause). |
| `opentelemetry-sdk` | >=1.45,<2 (1.46.1 locked) | Apache-2.0 | Imported directly for the tracer provider that keeps Langfuse's spans apart; it comes with `langfuse` anyway. |
| `httpx2` | >=2.18,<3 | BSD-3-Clause | The `pseudonymize` call; already used by `amp-cli` and the Anthropic SDK. |
| `starlette`, `uvicorn` | as the other services | BSD-3-Clause | The HTTP service. Starlette, like the other AMP services, not FastAPI as the spec's component list says: there is one route and no need for request models. |

| `pg8000` | >=1.31.8,<2 (1.31.8 locked) | BSD-3-Clause | The Postgres driver for the pgvector store. Pure Python and synchronous, like `VectorStore`: no C extension in the agent, and no event loop to run inside a synchronous call. `asyncpg` (Apache-2.0) is asynchronous only and compiled; `psycopg` is LGPL-3.0. Vectors go over as pgvector's text form, so no pgvector client package is needed. Brings `scramp` (MIT-0, SCRAM authentication), `asn1crypto` (MIT) and `python-dateutil` (BSD-3-Clause) with `tzdata` (Apache-2.0). |

Transitive packages released less than three days before they were locked were held at the release before (OpenTelemetry 1.46.1, `jiter` 0.19.0, `protobuf` 7.37.0).

## Open points

- **Postings removed from the corpus** stay in the pgvector table: ingest upserts and never deletes. The retriever gives the model only postings of the corpus it serves (`Retriever.posting`), so a stale vector costs a candidate slot, not a wrong citation. A corpus change that removes postings should drop the table.
- **The real-model eval** (T3, Claude Haiku 5.5 with a Sonnet 5.5 judge) and Langfuse dataset runs are not part of this package yet.
- **Retrieval across languages** is lexical: an English question about a German posting works through shared names and titles, not through meaning.

## Tests

`uv run pytest packages/amp-rag-agent` (T1). The PII service in the tests is the real one with the pinned spaCy models (installed on first use, as in `amp-pii-service`); the model is the mock, scripted per test. One test builds the key proxy with cargo.

The pgvector tests (the store contract, `test_pgvector.py`, the configuration and the eval comparison) need a real Postgres with pgvector. They use `AMP_TEST_PGVECTOR_DSN` if set; otherwise they start the image CI pins (`pgvector/pgvector:1.0.0-pg17` by digest, read from the python job's service container in `.github/workflows/ci.yml`) with Docker and remove it afterwards. With neither, they are skipped, unless `AMP_REQUIRE_PGVECTOR=1`: then they fail. CI sets both, against its service container, so there they always run.
