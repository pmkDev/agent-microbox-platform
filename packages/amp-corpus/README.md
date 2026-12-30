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

The reader splits records at LF, CRLF or CR. Unicode line breaks (U+0085, U+2028 and U+2029) inside a JSON string stay in the posting text.

## The generator

`amp-corpus-generate` (`src/amp_corpus/generate.py`) writes the file from invented lists of names, companies, cities and streets with a fixed seed, so the same code always writes the same corpus. A test checks that the committed file is exactly what it writes: change the generator, never the file, and move the eval baseline in the same pull request.

The phrasing varies so the eval is not trivial: names as full names, given names only (`Fragen beantwortet dir <given name> gern ...`, `Hi, I'm <given name>`), surnames after a form of address (`an Herrn Dr. <surname>`, `contact Ms <surname>`), in genitives (`Kais Team`, `<given name>'s team`), in quotes, signatures and founder sentences; German names with umlauts, hyphens, `von` and Turkish letters; e-mail addresses in prose, in lists and obfuscated (`name (at) domain`); phone numbers in about a dozen national and international formats; IBANs with and without spaces. A few postings have no PII at all, about one in eight names nobody. Salary ranges, reference numbers, postcodes, and city, company and product names are there as text that is not PII.

## Nothing is real

- Companies, cities and streets are invented; the tools a posting asks for (PostgreSQL, DATEV, Canva) are real products, as in any posting. People are random combinations of common given names and surnames; a combination that turned out to name a well-known person was changed.
- E-mail addresses are on `example.com`, `example.org` and `example.net` (reserved by RFC 2606), mostly on invented company subdomains such as `kranichsand.example.com`. Not on `.test`: Presidio rejects a domain without a public suffix, which no real address has, so it would measure the test data instead of the detector.
- UK phone numbers are from Ofcom's geographic ranges for drama (`020 7946 0xxx`, `0113 496 0xxx` and the like), which are never assigned. Not the drama mobile range `07700 900xxx`: libphonenumber, and so Presidio, rejects it as invalid, which no real mobile number is.
- IBANs are German, with a valid ISO 7064 check digit pair (Presidio discards an IBAN whose check fails, so an invalid one would test nothing) and a bank code starting with 0, which no German bank code does: its first digit is the clearing area, 1 to 8.
- German phone numbers are Bundesnetzagentur "drama numbers", reserved for media productions ([Rufnummern für Medienproduktionen](https://bundesnetzagentur.de/DE/Fachthemen/Telekommunikation/Nummerierung/DramaNumbers/artikel.html)): the Berlin landline block `030 23125 000` to `999`, the mobile block `0171 39200 00` to `99`, and the rule from the same page that a number with a `0` right after any area code (`089 0…`, `0221 0…`) is never a subscriber's, because no German subscriber number starts with 0. The page lists four more landline blocks (Frankfurt, Hamburg, Köln, München) and more mobile ranges; they were not used because the page could not be fetched when the generator was written. libphonenumber, and so Presidio, accepts all of these numbers as valid.

## A job-radar snapshot

`amp-corpus-import-job-radar SNAPSHOT --output FILE` (`src/amp_corpus/job_radar.py`; `-` for stdin or stdout) turns a snapshot of [job-radar](https://github.com/pmkDev/job-radar)'s CLI (`job-radar snapshot`, `.job-radar/snapshot.json`) into a gzip-compressed corpus in the format above, which `load_postings` reads when the path ends in `.gz`. `./setup --corpus job-radar=<path>` runs it ([docs/setup.md](../../docs/setup.md#a-job-radar-corpus)).

- Of the snapshot only `jobs` is read: each a job-radar `JobSummary` with `id`, `title`, `company`, `url`, `locations`, `workModel` and optionally `department`, `team`, `employmentType`, `compensation`, `postedOn` and `descriptionText`. A job without an id, title, company or URL is left out, a job listed twice is kept once.
- The posting `id` is `jr-` plus 12 hex digits of the SHA-256 of job-radar's id: stable across imports, unique, and without the source or board in it. `text` is the title, company, locations, work model, the optional fields and the posting's URL, then the full text where the snapshot has one. `remote_policy` is `remote`, `hybrid`, `onsite` or `unknown`; `salary` is `null` (job-radar's compensation is free text and stays in `text`); `tasks`, `requirements` and `contact` are empty; the language is guessed (`de` on a gender marker such as `(m/w/d)` or `:in`, or more German than English function words).
- These are real postings, so they carry no PII labels and are never part of the PII eval. They are written only where `--output` says, never committed, and the command prints counts only: no title, company or text, also not in an error message.
- A lone UTF-16 surrogate in a text (half an emoji, which JavaScript leaves behind when it cuts a string) is replaced with the Unicode replacement character U+FFFD when the posting is written; the job is still imported. The command still prints no posting text.
- The tests use an invented snapshot in job-radar's format, `tests/fixtures/job-radar-snapshot.json`.
