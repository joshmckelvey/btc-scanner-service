from __future__ import annotations
import asyncio
import datetime as dt
import hashlib
import hmac
import json
import os
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from . import VERSION
from .service import run_scan, OCR
from . import vision

app = FastAPI(title="BTC statement scanner", version=VERSION)
API_KEY = os.environ.get("SCANNER_API_KEY", "")
MAX_FILE_MB = 100
MAX_TOTAL_MB = 200
SCAN_TIMEOUT_S = int(os.environ.get("SCAN_TIMEOUT_S", "170"))   # per pack
JOB_TTL_S = 3600
_pool = ThreadPoolExecutor(max_workers=int(os.environ.get("SCAN_WORKERS", "2")))
_jobs: dict[str, dict] = {}   # verdicts only; uploaded files are never stored


def _auth(k: str):
    if not API_KEY or not hmac.compare_digest(k or "", API_KEY):
        raise HTTPException(401, "bad key")


def _gc():
    now = time.time()
    for k in [k for k, v in _jobs.items() if now - v["t"] > JOB_TTL_S]:
        _jobs.pop(k, None)


@app.get("/health")
def health():
    return {"ok": True, "version": VERSION, "ocr": OCR is not None, "ai_reader": vision.enabled(), "model": vision.MODEL() if vision.enabled() else None}


async def _read(files: list[UploadFile]):
    blobs, total = [], 0
    for f in files[:20]:
        b = await f.read()
        if len(b) > MAX_FILE_MB * 1024 * 1024:
            raise HTTPException(413, "file too large")
        total += len(b)
        if total > MAX_TOTAL_MB * 1024 * 1024:
            raise HTTPException(413, "too much data")
        blobs.append((f.filename or "file.pdf", b))
    return blobs


def _timeout_result(app_id: str, is_test: bool):
    return {"application_id": app_id, "status": "REVIEW", "outcome": "REVIEW", "message": "Scan timed out; saved for manual review.", "version": VERSION, "is_test": is_test}


def _callback(url: str, result: dict):
    body = json.dumps(result).encode()
    sig = hmac.new(API_KEY.encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "x-scanner-signature": sig})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception:
        pass


async def _job(job_id, blobs, kw, callback_url):
    loop = asyncio.get_running_loop()
    try:
        res = await asyncio.wait_for(loop.run_in_executor(_pool, lambda: run_scan(blobs, *kw)), SCAN_TIMEOUT_S)
    except asyncio.TimeoutError:
        res = _timeout_result(kw[0], kw[5])
    except Exception:
        res = {"application_id": kw[0], "status": "REVIEW", "outcome": "REVIEW", "message": "Scanner error; saved for manual review.", "version": VERSION, "is_test": kw[5]}
    res["job_id"] = job_id
    _jobs[job_id] = {"state": "done", "result": res, "t": time.time()}
    blobs.clear()
    if callback_url:
        await loop.run_in_executor(None, _callback, callback_url, res)


def _kw(application_id, business_name, dba, owner_name, today, is_test):
    d = dt.date.fromisoformat(today) if today else None
    return (application_id, business_name, dba, owner_name, d, is_test)


@app.post("/scan", status_code=202)
async def scan(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
               owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), callback_url: str = Form(""),
               x_api_key: str = Header("")):
    _auth(x_api_key)
    blobs = await _read(files)
    _gc()
    job_id = uuid.uuid4().hex
    _jobs[job_id] = {"state": "running", "t": time.time()}
    asyncio.get_running_loop().create_task(_job(job_id, blobs, _kw(application_id, business_name, dba, owner_name, today, is_test), callback_url))
    return {"job_id": job_id, "state": "running", "poll": f"/scan/{job_id}"}


@app.get("/scan/{job_id}")
def poll(job_id: str, x_api_key: str = Header("")):
    _auth(x_api_key)
    j = _jobs.get(job_id)
    if not j:
        raise HTTPException(404, "unknown or expired job")
    if j["state"] == "running":
        return JSONResponse({"job_id": job_id, "state": "running"}, status_code=202)
    return {"job_id": job_id, "state": "done", "result": j["result"]}


@app.post("/scan/sync")
async def scan_sync(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
                    owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), debug: bool = Form(False), x_api_key: str = Header("")):
    _auth(x_api_key)
    blobs = await _read(files)
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(loop.run_in_executor(_pool, lambda: run_scan(blobs, *_kw(application_id, business_name, dba, owner_name, today, is_test), debug=debug)), SCAN_TIMEOUT_S)
    except asyncio.TimeoutError:
        return _timeout_result(application_id, is_test)
