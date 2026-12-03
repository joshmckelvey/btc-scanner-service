from __future__ import annotations
import datetime as dt
import hmac
import os
from concurrent.futures import ThreadPoolExecutor
import asyncio

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile

from . import VERSION
from .service import run_scan, OCR

app = FastAPI(title="BTC statement scanner", version=VERSION)
API_KEY = os.environ.get("SCANNER_API_KEY", "")
MAX_FILE_MB = 100
MAX_TOTAL_MB = 200
SCAN_TIMEOUT_S = int(os.environ.get("SCAN_TIMEOUT_S", "90"))
_pool = ThreadPoolExecutor(max_workers=1)  # one scan at a time keeps memory flat
_sem = asyncio.Semaphore(1)


@app.get("/health")
def health():
    return {"ok": True, "version": VERSION, "ocr": OCR is not None}


@app.post("/scan")
async def scan(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
               owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), x_api_key: str = Header("")):
    if not API_KEY or not hmac.compare_digest(x_api_key, API_KEY):
        raise HTTPException(401, "bad key")
    blobs, total = [], 0
    for f in files[:20]:
        b = await f.read()
        if len(b) > MAX_FILE_MB * 1024 * 1024:
            raise HTTPException(413, "file too large")
        total += len(b)
        if total > MAX_TOTAL_MB * 1024 * 1024:
            raise HTTPException(413, "too much data")
        blobs.append((f.filename or "file.pdf", b))
    d = dt.date.fromisoformat(today) if today else None
    loop = asyncio.get_running_loop()
    async with _sem:
        try:
            return await asyncio.wait_for(loop.run_in_executor(_pool, lambda: run_scan(blobs, application_id, business_name, dba, owner_name, d, is_test)), SCAN_TIMEOUT_S)
        except asyncio.TimeoutError:
            return {"application_id": application_id, "status": "REVIEW", "outcome": "REVIEW", "message": "Scan timed out; saved for manual review.", "version": VERSION, "is_test": is_test}
