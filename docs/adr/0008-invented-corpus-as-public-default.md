# ADR-0008: The invented corpus as the public default

- Status: accepted (maintainer decision)
- Date: 2026-12-19
- Spec: [Corpus](../spec/amp.md#corpus), [Evals and the CI gate](../spec/amp.md#evals-and-the-ci-gate)

## Context

The RAG agent answers questions about job postings. The maintainer's job-radar holds real postings, but they carry personal data of third parties, and everything public in AMP (the repository, the evals, the evidence, the live demo) must be reproducible offline by a stranger. The PII eval needs labelled personal data.

Rejected: committing real postings, or using them as the default corpus. That publishes third-party personal data and makes setup depend on a private source.

## Decision

- The default corpus is about 200 invented job postings in German and English, committed to the repository.
- It contains planted PII (names, emails, phone numbers, IBANs). The planted PII is labelled and doubles as the PII eval dataset.
- It is the default everywhere: `./setup`, the CI gate, the real-model eval, the evidence and the live demo.
- `./setup --corpus job-radar` imports a snapshot from job-radar's CLI into an ignored local folder.
- No real posting is ever committed. No real-data result is used as public evidence, except one recorded clip.

## Consequences

- Eval numbers describe invented data; how well they transfer to real postings is not measured publicly.
- The PII detector's recall and precision are only as representative as the planted PII; the README says PII detection is never complete.
- The corpus is maintained as code: changes are reviewed and move the committed baselines.
