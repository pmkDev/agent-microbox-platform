# amp-eval

Eval runs (spec, Testing Decisions, seam 4): a dataset goes in, metrics come out, and they are compared with a committed baseline. `amp eval <dataset>` is this package's CLI (`amp-eval`); the `amp` command dispatches to it, so `amp eval` works wherever `amp-cli[eval]` is installed, with no cluster.

```sh
amp-pii-models install                # once: the pinned spaCy models, SHA-256 checked
amp eval pii                          # compare with baselines/pii.json; exit 1 below it
amp eval pii --write-baseline         # measure and write a new baseline, then commit it
```

It is a package of its own, not part of `amp-cli`, because it pulls in the PII service with Presidio and spaCy, which the run commands (`amp run`, `amp runs`, `amp kill`) do not need. The RAG agent's evals (retrieval, citations, refusal) join it as further datasets.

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
