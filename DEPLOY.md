# Existing Render deployment

The service runs the repository Dockerfile with one Uvicorn worker. Tesseract OCR and the English language package are installed in that image. The scanner also enforces one active pack and a bounded waiting queue.

Keep `SCANNER_API_KEY` in Render's managed Environment settings and the website's corresponding server-only setting. Do not rotate, print, copy into source code, or commit credentials during a scanner repair. Optional AI configuration retains the already configured model/provider. A repair does not require a service-plan change or another paid resource.

Run the focused synthetic/mocked regression tests before deployment. If automatic deploys are OFF, push the tested commit and trigger one manual deploy of this service. Verify `/health` shows the new version and OCR availability, then run a flagged BTC Test scanner pack with no callback and no external hooks.

`SCAN_TIMEOUT_S` defaults to 130 seconds and is capped at 135 seconds. OCR/AI share the request deadline. `SCAN_WORKERS` cannot increase pack concurrency; the scanner deliberately runs one pack at a time. The input limits are 25 MiB per file, 50 MiB per pack and 20 files.

Uploaded bank statements are not persisted by scanner code or logged. Completed results/jobs remain in process memory for one hour. Render instance replacement/deploy can still interrupt a job: polling then returns a neutral REVIEW, not a fake completed read. True durable recovery would require an explicitly provisioned durable backend; none is added by this release.

The current polling integration does not use callbacks. If callbacks are intentionally configured later, `SCANNER_CALLBACK_HOSTS` must contain the exact approved HTTPS hosts. BTC Test callbacks are always suppressed.

`VERIFIED_BACKUP_ENABLED=1` selects the source-verified AI backup when the existing `VISION_ENABLED` and provider key are configured. The model and provider credentials stay unchanged. With this flag on, the older text/vision fallbacks do not compete for the remaining scan deadline. Strong native reads and recognized damaged native statements never call the backup. `/health` reports `verified_backup` without exposing configuration values or documents.

The backup reads every supplied physical page within the existing AI limits. It proposes quoted facts; local code checks source pages, identity, printed totals, cents and balance coverage. A complete transaction ledger also requires bank-printed credit/debit counts and matching totals. Missing pages, unverifiable source quotes, incomplete rows or an exhausted deadline remain REVIEW. AI assertions and a claimed negative-day count cannot approve a pack. Qualification thresholds and the oldest-month exception are unchanged.
