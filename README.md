# BTC statement scanner

Standalone scanner service. Upload statements and receive a screening result; the website keeps its saved application and original documents independently. Screening rules are in `scanner/rules.py`.

## API

`GET /health` reports version, OCR availability and the configured AI reader/model. Credentials are never returned.

`POST /scan` uses multipart form data and the `x-api-key` header. Repeated `files` fields contain PDF/JPG/PNG/WebP statement files; supported images use the same extraction and month rules. Other fields are `application_id`, `business_name`, `dba`, `owner_name`, optional `today` (`YYYY-MM-DD` Eastern calendar date), and `is_test` (true for BTC Test).

The response is HTTP 202 with `job_id`, `state` and a relative `poll` URL. Poll `GET /scan/{job_id}` with the same API key. HTTP 202 means queued/running; HTTP 200 means done and the verdict is in `result`.

`POST /scan/sync` accepts the same fields and optional `debug=true`, returning the result directly. Debug output contains sensitive model extraction data and must not be logged or shared publicly.

Every completed screening or recovery result contains `status` (`PASS`, `FAIL`, `REVIEW`), `outcome`, `next_screen`, `screen_message`, financial readings, month coverage, and version. Authentication/invalid input still uses normal HTTP 401/422/413 errors. Timeouts, overload and interrupted/expired jobs return a neutral REVIEW result with a compatible screen; they never invent an approval or zero negative days.

## Screening policy

The requested four-month window has grace through the fifth inclusive and advances at midnight Eastern on the sixth, year-round. During grace, an already available newer window is also accepted. For example, December 1–5 accepts July–October or August–November; from December 6 only August–November applies. Only the oldest month may be missing. A middle/newest gap is incomplete, even when three statements are readable.

Average monthly gross bank deposits must be at least $5,000. Deposit sources are not filtered or netted against withdrawals. Ten or more verified negative calendar days is DNQ. Balances are carried over non-transaction days only when supporting transaction/daily-balance evidence reconciles. Unknown daily coverage stays REVIEW and `negative_days_total=null`; `negative_days_known_total` is separately labeled evidence, not a complete count. The old `NEG_UNKNOWN_POLICY=pass` setting no longer promotes unknown values.

Personal accounts without a business title/DBA are DNQ, except the existing $15,000+ month safety rule sends them to a person. A business transfer counterparty does not make a personal account business. Confirmed personal-plus-DBA accounts are labeled `personal_dba`. Weak AI totals, unresolved account titles, multiple-account conflicts or competing period totals stay REVIEW. Exact duplicate evidence is not counted twice.

## Readers and resource bounds

Native PDF extraction runs first. Wells Fargo current activity-summary dates, printed Deposits/Additions, positional transaction columns, repeated headers and end-of-day balances are supported. Native statement-month attribution retains the period-midpoint convention; it is not blindly changed to statement-ending month for every bank.

Local Tesseract OCR is available even when AI is enabled. OCR has a per-page timeout and shares the overall request budget with other readers. Optional AI fallback uses bounded page groups, serial calls, limited transient retries and the same deadline. Partial groups cannot prove complete daily coverage. Printed financial and daily-balance evidence are validated in code; a model's unsupported claimed count is insufficient.

One pack runs at a time, with at most one waiting pack. Files are capped at 25 MiB each, 50 MiB per pack, and 20 files; excessive requests fail safely without silently dropping members. Normal native packs do not require paid AI calls. Request completion is bounded below the website's 150-second poll deadline.

Jobs/results are currently memory-only with a one-hour completed-result TTL. They are not durably recoverable across Render instance replacement/deployment. A valid lost job ID returns neutral REVIEW instead of an unexpected polling 404; this is fail-safe recovery, not durable storage. No new database, disk plan or other paid service is provisioned. The scanner does not persist uploaded bank statements or log their content.

Callbacks are optional and unused by the website's polling path. They require an explicitly configured `SCANNER_CALLBACK_HOSTS` HTTPS allowlist, reject redirects, and never send for `is_test=true`.

## Local tests

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
# Keep all provider credentials unset for local regression tests.
python -m pytest tests -q
```

`tests/gen_fixtures.py` generates fictitious local statements. Never add real applicant statements, account identifiers, credentials or raw results to this repository.

## Deployment

See `DEPLOY.md`. The current Render service uses a single Uvicorn worker. Deployments must preserve the scanner API key and other managed secrets. No website funnel changes are needed for this API contract.
