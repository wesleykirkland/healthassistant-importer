# healthassistant-importer

A small web app you run on your own machine. You upload the documents a practice
gives you (visit notes, lab reports, any other PDF or scan, FHIR exports). It shows
what it read from each one, where every record would go in
[Health Assistant](https://github.com/health-assistant-io/health-assistant) and what
would not be imported, and it imports only what you confirm.

It is for providers that offer no API to connect to: portals that hand out only PDF
prints, or paper. When a provider has a FHIR API, connect it through
[YourPHR](https://github.com/jwilleke/yourphr) and
[yourphr-sync](https://github.com/wesleykirkland/yourphr-sync) instead. This app uses
the same import code as yourphr-sync (`phr_sync`), so its records look the same.

## What it reads

| Document | How | Records |
| --- | --- | --- |
| **athenaPractice (Centricity) chart prints**, e.g. from ezAccess portals: office visits and other chart notes | the PDF's text | the visit with its doctor and facility; diagnoses (ICD-10); past medical and surgical history; family history; smoking status; vital signs (blood pressure as one reading); active medications; the whole note as text on the visit; the PDF |
| **athenaPractice lab reports** (the lab system's results lines; often a picture of text) | the PDF's text, else OCR, read six times at different resolutions and compared | each result with its unit, reference range and flag (LOINC-coded when the test is known); one lab report per panel; the PDF |
| **athenahealth patient portal test results** (the browser's print of a result: a card per test, "Expected range", the value) | the PDF's text, else OCR, compared across passes | each result with its unit, range and flag, and the lab's comment on it as a note; a lab report named after the test, dated the day the portal gives; the PDF |
| **lab reports in any other layout**: a lab's own report (Quest, LabCorp, a hospital lab), another portal's print, a scan or a photo of one | the PDF's text, else OCR, compared across passes | each result, as a results line (flag, unit and range in whichever columns the lab prints them) or a card; the patient, birth date and chart number the report names; dated by the collection date, else the date it was resulted, else the first date it prints (saying so); the PDF |
| **FHIR R4 JSON**: a Bundle, a single resource or a list | as it is | every resource, except the Patient |
| **any other PDF or image** | nothing is read from it | the file, as a document on the chart. Health Assistant can read it itself (its OCR and AI extraction) if you tick that |

A document is taken for a lab report when at least one of its results is plainly one:
a test the code table knows, with a plausible value and its range or a unit it is
reported in. A lab report that gives no date for its results, or whose date the OCR
passes do not agree on, is held back (a reading filed on the wrong day sits in the
wrong place on every trend); its file is still kept. A test's printed name that OCR
misread ("pit" for "plt") is matched with the characters OCR confuses read alike.

To support another layout, add a reader: see `src/ha_importer/readers/__init__.py`.

### Lab codes and units

A lab result gets a LOINC code when its printed name is one of the 160-odd tests in
`src/ha_importer/codes.py`: the metabolic panel, blood count with differential,
lipids, thyroid, iron studies, hormones, vitamins, coagulation, urine chemistry,
tumor and cardiac markers. Any other test is still imported, under its printed name
and without a code. To give it one, add it to `TESTS`. The table, not LOINC, picks
the code, because LOINC has dozens of codes a report could mean by "Sodium" (serum,
blood, urine, 24-hour urine, ...).

Units are kept with their UCUM code. The usual lab spellings (`x10E3/uL`, `mcg/dL`,
`mIU/mL`) are in the table; any other unit is read by UCUM's grammar and its full
table of units, which ships with the app.

LOINC's own table is optional. Download it from
[loinc.org](https://loinc.org/downloads/) (free, with an account) and set
`loinc_table` to the zip or to its `LoincTable/Loinc.csv`. Then `ha-importer check`
checks every code the app uses against it. A FHIR file's LOINC-coded record with no
name of its own is shown by LOINC's name, and a code LOINC does not have, or has
deprecated, is flagged. Without the table, a mistyped LOINC code is still caught by
its check digit.

## The confirmation screen

For each document it shows:

- what was read: the document's kind, date, and the patient it names (with a warning
  and a hold on everything when that person's birth date differs from the chart's);
- every record, with the value as read, the line it was read from, and either where
  it lands in Health Assistant (*Visit*, *Lab result*, *Vital sign*, *Condition
  (clinical event)*, *Medication*, *Visit note*, *Document*, ...) or why it will not
  be imported;
- what it saw in the document but does not make into records (the exam, the review of
  systems, the plan; they stay in the note's full text).

A box per record leaves it out. A lab value that OCR could not read for certain is
held back until you type the number the document prints. Before anything is sent,
each record is checked the way Health Assistant will check it (FHIR R4B), because one
invalid record makes it refuse the whole import.

Importing the same document again updates the same rows: record ids come from the
source, the chart number and the record's content, never from the file.

## Running it

It needs [poppler](https://poppler.freedesktop.org/) and
[tesseract](https://github.com/tesseract-ocr/tesseract) on the PATH
(`brew install poppler tesseract`, or `apt-get install poppler-utils tesseract-ocr`),
and [mise](https://mise.jdx.dev) for the rest:

```sh
mise bootstrap --only tools,task   # Python and uv, then .venv
cp examples/config.example.toml ~/.config/healthassistant-importer/config.toml  # edit it
mise run serve                     # http://127.0.0.1:8765
```

Or the image, which carries poppler and tesseract:

```sh
docker run --rm -p 127.0.0.1:8765:8765 \
  -v ~/.config/healthassistant-importer/config.toml:/config/config.toml:ro \
  ghcr.io/wesleykirkland/healthassistant-importer:latest
```

To use LOINC's table in the container, mount it too:
`-v ~/Downloads/Loinc_2.81.zip:/data/loinc.zip:ro -e HA_IMPORTER_LOINC=/data/loinc.zip`.

Sign in with a Health Assistant account that has the **Manager** role and no MFA:
the import endpoint accepts no API token, and an admin must use MFA. The account is
used only for the session; nothing is saved.

From the command line, without importing anything:

```sh
uv run ha-importer read visit.pdf labs.pdf             # what would be imported, and where
uv run ha-importer read --json --resources visit.pdf   # the FHIR too
uv run ha-importer check                               # config, tools, LOINC; exit 2 when unusable
```

## Privacy

The app listens on 127.0.0.1 and answers only to the host names in `allowed_hosts`.
Uploads, what was read from them and the Health Assistant session live in memory and
are gone when you sign out or stop it. The session cookie is `SameSite=Strict`.

Do not add real medical documents to this repository, not even in an issue: the test
fixtures are synthetic and generated by the tests.

## Telemetry

`ha-importer serve` pushes traces and metrics over OTLP when, and only when, the
standard OpenTelemetry variables name an endpoint (the image sets none):

| Variable | |
| --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | e.g. `http://otel-collector:4318`; unset: telemetry is off |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `..._METRICS_ENDPOINT` | one signal only |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` (the default, and the only one bundled) |
| `OTEL_SERVICE_NAME` | default `ha-importer` |
| `OTEL_TRACES_EXPORTER` / `OTEL_METRICS_EXPORTER` | `none` turns one off |
| `OTEL_METRIC_EXPORT_INTERVAL` | milliseconds, default 30000 |
| `OTEL_SDK_DISABLED=true` | everything off |

**Traces.** A server span per request, named by its route template
(`POST /review/{batch_id}`; `/healthz` and `/static` are left out), with spans under it
for reading each document (reader, text layer or OCR, pages, OCR passes, how many
records, skipped lines and issues by level), each `pdftotext`/`pdftoppm`/`tesseract`
run (tool, resolution, exit status, duration), each OCR pass, the OCR consensus
(results, issues by level), the check of what Health Assistant already has (one span
per list, with its count or its failure), the plan (records by destination, imported
or why not, as counts) and the import (bundle chunks with created/updated/error
counts). yourphr-sync's own spans (clinical events, visits, documents) nest under
the import, and every call to Health Assistant is a client span.

**Metrics.** `ha_importer_documents_read{reader,how}`,
`ha_importer_records{destination,outcome}` (at import), `ha_importer_ocr_duration`
(seconds), `ha_importer_tool_failures{tool,failure}`,
`ha_importer_import_failures{stage}`, and the HTTP server and client durations.

**What is redacted, and how.** Nothing about the person leaves: not the name, birth
date, chart number or Health Assistant patient id, not a document's title, kind or file
name, not a record's label, value, unit or note, not a drug, diagnosis, allergy,
doctor or facility, not the sign-in email. This is enforced where data leaves the
process, not at each call site (`src/ha_importer/redact.py`):

- every span and metric point goes through a redacting exporter, an **allowlist**:
  HTTP method, route, status, scheme, host and port; our own `ha_importer.*` and
  yourphr-sync's `phr_sync.*` keys only as numbers and booleans, or as one of a
  declared set of words (reader names, destinations, outcomes, tools, lists). Any other
  attribute is dropped (a span counts them in `ha_importer.redacted`), and a value
  outside its set becomes `other`;
- URLs keep scheme, host and path, every path segment that is not a plain word
  becoming `{id}` (`{batch_id}` after `/review/`); query strings, fragments and user
  info are dropped. A server span's path is its route template;
- a span name must be one in use or an HTTP method with a path template;
- an exception keeps only its type: its message and stack trace are dropped, and so
  is every status description;
- the resource keeps only `service.*`, `telemetry.sdk.*` and the deployment
  environment; metric exemplars are dropped.

Logs go to stdout only, never to the collector. Each line ends with `trace_id=<hex>`
while a span is active. Our lines carry counts and statuses; any text argument not
marked safe is printed as `<redacted>`; other libraries' messages are withheld (only
the logger and level are printed); no traceback or exception message is ever printed,
only the type. Uvicorn's access lines show method, path (no query string, the batch as
`{batch_id}`) and status, not the client address. yourphr-sync's lines, which name
doctors and records, stay with the import's result page and are not printed.

`tests/test_telemetry_canary.py` runs a whole session (sign in, a visit and a scanned
lab report, the existing-records check, the import) with telemetry on, checks that
none of the fictional person's details appear in any span, metric or log line, and
that every stage has its spans.

## Development

```sh
mise run check   # ruff, arbitre (workflows), tests with 100% branch coverage
mise run e2e     # the image against a pinned Health Assistant (needs Docker)
mise run image   # build ha-importer:dev
```

`tests/data` holds made-up fixture documents (written by `tests/data/make_pdfs.py`, kept
with Git LFS: run `git lfs pull` after cloning): athenaPractice prints, a patient
portal's test results and two reference labs' reports, as text and as scans. To add one
without rewriting the others' pixels, name it: `uv run python tests/data/make_pdfs.py
new-fixture.pdf`. `tests/test_r2r.py` checks each reads to
the records in its `<name>.r2r.json`; after an intended change, rewrite those with
`UPDATE_R2R=1 uv run pytest tests/test_r2r.py` and review the diff.

CI runs `mise run check` on every pull request, and the e2e test when the image or
the test changes. A release (Actions -> release) computes the version from the
Conventional Commits since the last tag, runs the e2e test on the image, then
publishes `ghcr.io/wesleykirkland/healthassistant-importer` and tags it.

## License

GPL-3.0-only (as yourphr-sync and Health Assistant).

`src/ha_importer/data/ucum-essence.xml` is the Unified Code for Units of Measure
(UCUM), Copyright © Regenstrief Institute, Inc. All rights reserved. It is shipped
unmodified under the UCUM License (`src/ha_importer/data/UCUM-LICENSE.md`,
<https://unitsofmeasure.org/license>), without warranties of any kind.

This material contains content from LOINC (<https://loinc.org>). LOINC is copyright
© Regenstrief Institute, Inc. and the Logical Observation Identifiers Names and Codes
(LOINC) Committee and is available at no cost under the license at
<https://loinc.org/license>. LOINC® is a registered United States trademark of
Regenstrief Institute, Inc. LOINC's table itself is not shipped.
