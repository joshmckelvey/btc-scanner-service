# Deploy on Render (about $25/mo; $7 plan possible)
Josh must do (no card entry by any bot):
1. Create/sign in to a Render account (render.com), add a payment card in Billing.
2. Put this folder in a private GitHub repo (or give ops the zip) and in Render choose New > Blueprint, pick the repo (render.yaml is included).
3. In the service Environment tab set SCANNER_API_KEY to a long random value, and give the same value to whoever wires the site.
4. Deploy. Open https://<service>.onrender.com/health, expect {"ok":true,...,"ocr":true}.
Plan: `standard` ($25: 1 CPU, 2 GB) is the safe pick because OCR of scanned pages uses more memory. Measured locally, text-PDF scans peak around 100 MB, so `starter` ($7, 512 MB) can work if no OCR-heavy packs show up. Memory is the thing Manus's host ran out of.
Railway works too (Dockerfile only), usage-priced, roughly $5-20/mo for this load.
Never log or store statements on the service. It keeps nothing on disk.
