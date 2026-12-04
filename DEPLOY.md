# Deploy on Render (about $25/mo; $7 plan possible)
Josh must do (no card entry by any bot):
1. Create/sign in to a Render account (render.com), add a payment card in Billing.
2. Put this folder in a private GitHub repo (or give ops the zip) and in Render choose New > Blueprint, pick the repo (render.yaml is included).
3. In the service Environment tab set SCANNER_API_KEY to a long random value, and give the same value to whoever wires the site.
4. Deploy. Open https://<service>.onrender.com/health, expect {"ok":true,...,"ocr":true}.
Plan: `starter` (512 MB) is the target. The service reads one pack at a time and OCRs one page at a time, so a batch of scans does not have to be slowed down by hand and does not need a larger instance. `GET /health` reports `ocr: true` when tesseract is available.
Job verdicts (not the PDFs) are written to sqlite at `SCAN_JOBS_DB`. render.yaml attaches a 1 GB disk at `/var/scanner` so a memory restart does not forget job ids. Adding that disk keeps the service on one instance. Statement files are written under `/tmp` and deleted when the scan finishes.
Railway works too (Dockerfile only), usage-priced, roughly $5-20/mo for this load. Point `SCAN_JOBS_DB` at a path that survives restarts if you need the same poll behavior.
Never log statement contents. Never keep the uploaded PDFs.
