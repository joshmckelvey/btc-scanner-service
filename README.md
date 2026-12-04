# BTC statement scanner (standalone service)

POST uploaded statements, get a JSON verdict. Rules live in `scanner/rules.py` and match Josh's screen rules.

## API
`GET /health`
`POST /scan` (multipart, header `x-api-key: <SCANNER_API_KEY>`)
- `files` (1..20 PDF/JPG/PNG), `application_id`, `business_name`, `dba`, `owner_name`, `today` (YYYY-MM-DD ET, optional), `is_test` (true for BTC Test)
Returns: `status` PASS|FAIL|REVIEW, `outcome` PASS|DNQ_PERSONAL_BANK|DNQ_LOW_REV|DNQ_NEG_DAYS|MISSING_ITEMS|REVIEW, `message`,
`missing_items_text`, `required_months`, `months_found`, `months_missing`, `avg_monthly_deposits`, `negative_days_total`, `account_type`,
`dba_check`, `months[]`, `elapsed_ms`, `peak_rss_mb`. It never raises: any error or timeout comes back as REVIEW.

## Rules
- Window: last 4 full months, rolls on the 3rd, held all month (Dec 2 = Jul-Oct, Dec 3 = Aug-Nov).
- One missing month is OK (3 of 4). Fewer than 3 readable = MISSING_ITEMS.
- Personal account with no business name or DBA on it = DNQ_PERSONAL_BANK. (A "business name" equal to the owner's own name does not count.)
- Average monthly deposits under $5,000 = DNQ_LOW_REV. Deposit sources are never questioned (gross deposits).
- 10+ negative-balance days across the months = DNQ_NEG_DAYS (every calendar day counted, balance carried forward).
- Safety: any month at $15K+ gross can never be DNQ personal or DNQ low rev, it goes to REVIEW.
- Unreadable, unclear business/personal, or daily balances that cannot be fully read = REVIEW (`NEG_UNKNOWN_POLICY=pass` makes the last one pass). An unknown negative-day count is not treated as zero.
- Text PDFs are read from the text layer. Pages with no text (scans, photos) are OCR'd locally; tesseract is installed in the Docker image. The AI reader, if enabled, is only asked about sections that still do not reconcile, a few pages at a time.
- `POST /scan` returns a job id immediately. The verdict is stored (not the PDF) so `GET /scan/{job_id}` still works after a restart when `SCAN_JOBS_DB` is on the Render disk. A job that was still running when the process died comes back as REVIEW, not 404.

## Run / test
    python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
    python tests/gen_fixtures.py && python -m pytest tests -q && python tests/run_fixtures.py
    SCANNER_API_KEY=changeme uvicorn scanner.api:app --port 8099

## Deploy (Render)
See DEPLOY.md.
