# amp-corpus

The invented corpus ([ADR-0008](../../docs/adr/0008-invented-corpus-as-public-default.md)): 200 job postings, 100 in German and 100 in English, with planted PII labelled by exact character span. It is the default corpus of the RAG agent and the dataset of the PII eval (`amp eval pii`, in [`amp-eval`](../amp-eval/README.md)).

```python
from amp_corpus import load_postings

for posting in load_postings():  # the committed corpus
    posting.text  # the posting as a reader sees it
    posting.pii  # PiiLabel(entity_type, start, end, value), by position
```

## Format

`src/amp_corpus/data/postings.jsonl`, one posting per line: `id` (`de-001` ... `en-100`), `language`, `title`, `company`, `location`, `remote_policy` (`onsite`, `hybrid`, `remote`), `salary` (`minimum`, `maximum`, `currency` per year, or `null`), `description`, `tasks`, `requirements`, `contact`, `text` and `pii`. The structured fields repeat parts of `text`; the labels point into `text`. Entity types are named as the PII service names them: `PERSON`, `EMAIL_ADDRESS`, `PHONE_NUMBER`, `IBAN_CODE`.

## The generator

`amp-corpus-generate` (`src/amp_corpus/generate.py`) writes the file from invented lists of names, companies, cities and streets with a fixed seed, so the same code always writes the same corpus. A test checks that the committed file is exactly what it writes: change the generator, never the file, and move the eval baseline in the same pull request.

The phrasing varies so the eval is not trivial: names as full names, given names only (`Fragen beantwortet dir <given name> gern ...`, `Hi, I'm <given name>`), surnames after a form of address (`an Herrn Dr. <surname>`, `contact Ms <surname>`), in genitives (`Kais Team`, `<given name>'s team`), in quotes, signatures and founder sentences; German names with umlauts, hyphens, `von` and Turkish letters; e-mail addresses in prose, in lists and obfuscated (`name (at) domain`); phone numbers in about a dozen national and international formats; IBANs with and without spaces. A few postings have no PII at all, about one in ten names nobody. Salary ranges, reference numbers, postcodes, and city, company and product names are there as text that is not PII.

## Nothing is real

- Companies, cities and streets are invented; the tools a posting asks for (PostgreSQL, DATEV, Canva) are real products, as in any posting. People are random combinations of common given names and surnames; a combination that turned out to name a well-known person was changed.
- E-mail addresses are on `example.com`, `example.org` and `example.net` (reserved by RFC 2606), mostly on invented company subdomains such as `kranichsand.example.com`. Not on `.test`: Presidio rejects a domain without a public suffix, which no real address has, so it would measure the test data instead of the detector.
- UK phone numbers are from Ofcom's geographic ranges for drama (`020 7946 0xxx`, `0113 496 0xxx` and the like), which are never assigned. Not the drama mobile range `07700 900xxx`: libphonenumber, and so Presidio, rejects it as invalid, which no real mobile number is.
- IBANs are German, with a valid ISO 7064 check digit pair (Presidio discards an IBAN whose check fails, so an invalid one would test nothing) and a bank code starting with 0, which no German bank code does: its first digit is the clearing area, 1 to 8.
- German phone numbers use real area codes and mobile prefixes with random subscriber numbers, and may coincide with an assigned number. The Bundesnetzagentur reserves numbers for media productions ("drama numbers"), but its list could not be fetched when the corpus was written; switching the generator to it is a good follow-up. The corpus is never used to call or message anyone.
