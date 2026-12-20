# amp-eval

Eval runs (spec, Testing Decisions, seam 4): a dataset goes in, metrics come out, and they are compared with a committed baseline. `amp eval <dataset>` is this package's CLI (`amp-eval`); the `amp` command dispatches to it, so `amp eval` works wherever `amp-cli[eval]` is installed, with no cluster.

```sh
amp-pii-models install                # once: the pinned spaCy models, SHA-256 checked
amp eval pii                          # compare with baselines/pii.json; exit 1 below it
amp eval pii --write-baseline         # measure and write a new baseline, then commit it
amp eval rag                          # compare with baselines/rag.json; exit 1 below it
amp eval rag --write-baseline         # measure and write a new baseline, then commit it
amp eval rag --write-mock-fixtures    # after a dataset change: the mock model's script
amp eval rag --real --upstream URL --report-dir DIR   # the real-model eval (T3, in CI)
amp-wif-token --credential-file FILE  # CI: keep the key proxy's federated token current
```

It is a package of its own, not part of `amp-cli`, because it pulls in the PII service with Presidio and spaCy, which the run commands (`amp run`, `amp runs`, `amp kill`) do not need.

## `pii`

The PII service's detector, built as deployed (`PresidioDetector` with the pinned models and the default entity types), runs over every posting of the invented corpus ([`amp-corpus`](../amp-corpus/README.md)), one text per posting, and is scored per entity type and per corpus language, plus `all`:

- **Recall**: labels whose every character is covered by findings of the same entity type, over all labels. A finding of "Lena" in "Lena Brandt" leaves the surname readable, so the label does not count as recalled.
- **Precision**: findings that overlap a label of the same entity type, over all findings. Anything else the detector reports is a false positive, including entity types the corpus never plants (`CREDIT_CARD`, `IP_ADDRESS`).

Exit codes: 0 every metric holds, 1 a metric is below its baseline minus the tolerance (or the baseline was measured on another corpus), 2 the eval cannot run (no baseline, no models). CI runs it in the T1 `python` job on every push and pull request.

### The baseline

`src/amp_eval/baselines/pii.json` holds recall and precision per row, rounded to four places, a tolerance (0.01, absolute), the spaCy models it was measured with, and the SHA-256 of the corpus file. On any other corpus the eval fails: a corpus change moves the baseline in the same pull request (ADR-0008). Where the baseline had no findings of an entity type, any wrong finding of that type fails. A metric more than the tolerance above its baseline is reported, so the baseline can be raised.

The detector is deterministic, so the tolerance only absorbs platform differences; one more missed name in a language moves recall by about 0.007.

### Current numbers

| Entity type | Language | Labels | Recall | Precision |
|---|---|---|---|---|
| PERSON | de | 134 | 0.89 | 0.68 |
| PERSON | en | 186 | 0.96 | 0.61 |
| EMAIL_ADDRESS | de | 66 | 0.91 | 1.00 |
| EMAIL_ADDRESS | en | 69 | 0.91 | 1.00 |
| PHONE_NUMBER | de | 68 | 1.00 | 0.91 |
| PHONE_NUMBER | en | 50 | 1.00 | 1.00 |
| IBAN_CODE | de | 39 | 1.00 | 1.00 |
| IBAN_CODE | en | 26 | 1.00 | 1.00 |

What the detector gets wrong, on this corpus:

- **Names alone.** Given names on their own (`Aisha`, `Kai`, `Elif`, `Zoe`) and surnames after `Frau`, `Herr` or `Ms` (`Wendland`, `Zander`, `von Hagen`) are nearly all of the misses. The PII service's session memory catches a value it has seen once elsewhere in a session; the detector alone does not.
- **Obfuscated e-mail addresses** (`name (at) domain`) are never found. They are all of the e-mail misses.
- **Place, company and product names as people.** Most false positives are invented cities (`Ashford Vale`, `Thistlebury`), company names (`Kranichsand`, `Lindgrünau`), tools (`Xero`, `Canva`, `Sage`), German nouns (`Datenpipelines`) and German words at the start of a sentence (`Schick deine Unterlagen ...`, `Du`). They cost little, since a false positive is re-identified in the answer, but they make English `PERSON` precision the lowest number in the table.
- **German salary ranges as phone numbers.** `70.000–81.000` passes as a valid German number; about one German posting with a salary in ten loses its salary range to a pseudonym.

## `rag`

The RAG agent ([`amp-rag-agent`](../amp-rag-agent/README.md)) as deployed, over the committed corpus, with its model calls going through the real PII service (the pinned spaCy models) to the mock model. Each question of `src/amp_eval/datasets/rag.json` is answerable (it names the gold postings that answer it) or unanswerable, and holds the reply the mock gives the way a model would: an answer with citations (posting id and quote), or a refusal. The mock's script is made from the dataset; the same replies ship in the mock model's packaged script (`rag-fixtures.json`, written by `--write-mock-fixtures`), so the deployed mock answers the eval questions too, and a test checks the two agree.

- **recall_at_k**: over answerable questions, the share of gold postings in the top `k` (5) the agent retrieves.
- **mrr**: over answerable questions, the mean reciprocal rank of the first gold posting in the top `k` (0 when none is there).
- **citation_validity**: over answerable questions, the citations that hold (the posting was given to the model and contains the quote) over all the mock proposed. A gold posting that retrieval missed makes its citation fail.
- **refusal_accuracy**: over all questions, the share where the agent refused exactly when the question is unanswerable. A missed gold posting makes the agent refuse an answerable question.

On the mock model, retrieval is measured as it is; citations and refusals measure what the agent does with what a model answers, not a model's judgement. Four unanswerable questions are traps for the agent's guard: the mock invents a quote, cites a posting that does not exist, cites a real posting it was not given, or answers without a citation. The agent must refuse all four. The real-model eval (T3) is where the model's own judgement is measured.

The eval ingests the corpus into the in-memory vector store; `evaluate(..., store=...)` takes another. On pgvector it gives the same result, question by question (`test_the_committed_dataset_gives_the_same_result_on_pgvector`, see [`amp-rag-agent`](../amp-rag-agent/README.md#pgvector)).

The dataset has 40 questions: 30 answerable (German and English, six asking across languages, seven with two to four gold postings, six paraphrased without the exact title) and 10 unanswerable. It was written from the corpus's structured fields and reviewed; the answerable questions name title, company and town or a reference number, except the paraphrased ones, which is where retrieval misses.

The baseline (`src/amp_eval/baselines/rag.json`) holds the four metrics, `k`, a tolerance (0.01, absolute) and the SHA-256 of the corpus and of the dataset; on any other corpus or dataset the eval fails, and the change moves the baseline in the same pull request. Exit codes as for `pii`. Everything is deterministic, so one question more or less moves a metric by 0.025 to 0.033, beyond the tolerance.

### Current numbers

| Metric | Value |
|---|---|
| recall@5 | 0.96 |
| MRR | 0.95 |
| citation validity | 0.90 |
| refusal accuracy | 1.00 |

The misses are the paraphrased questions: an English question about remote data pipeline jobs in Haselbrück finds one of its two German postings only at rank 5, and a German question for care jobs ("Pflege") in Eastholm finds one of four English postings, at rank 5, through the town alone.

## `rag --real`

The real-model eval (T3), run by `.github/workflows/evals.yml`: the RAG agent on Claude Haiku 5.5 and an LLM judge on Claude Sonnet 5.5 (groundedness and answer quality, structured output, a strict rubric), both through the PII service to `--upstream` (the key proxy in CI), under a hard cost ceiling (`--ceiling-usd`, default 1) checked from usage before every call. It compares with `src/amp_eval/baselines/rag-real.json`, separate from the mock baseline, with a tolerance per metric, writes a report directory, and records a complete run as a Langfuse dataset run when Langfuse keys are set. Exit codes: 0 pass, 1 below or off the baseline, 2 cannot run, 3 stopped at the cost ceiling.

`amp-wif-token` is the token refresher: it exchanges the job's GitHub OIDC token for a short-lived Anthropic token by Workload Identity Federation and keeps the key proxy's credential file current, never printing the token.

What runs where, the judge, the ceiling and the maintainer's one-time setup: [docs/evals.md](../../docs/evals.md). The T1 tests run all of it on the mock model with a fake clock and pricing table.
