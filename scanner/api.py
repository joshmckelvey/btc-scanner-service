from __future__ import annotations
import asyncio
import datetime as dt
import gc
import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from . import VERSION, jobs
from .service import run_scan, OCR
from . import vision


@asynccontextmanager
async def _lifespan(_app):
    jobs.reopen()
    jobs.recover_interrupted(VERSION)
    _sweep_tmp()
    yield


app = FastAPI(title="BTC statement scanner", version=VERSION, lifespan=_lifespan)
MAX_FILE_MB = 100
MAX_TOTAL_MB = 200
SCAN_TIMEOUT_S = int(os.environ.get("SCAN_TIMEOUT_S", "170"))   # per pack
JOB_TTL_S = 3600
# One scan at a time is what keeps a 512 MB instance inside its limit.
_pool = ThreadPoolExecutor(max_workers=max(1, int(os.environ.get("SCAN_WORKERS", "1"))))
SCAN_TMP = os.environ.get("SCAN_TMP", os.path.join(tempfile.gettempdir(), "btc-scans"))


def _api_key() -> str:
    return os.environ.get("SCANNER_API_KEY", "")


def _auth(k: str):
    key = _api_key()
    if not key or not hmac.compare_digest(k or "", key):
        raise HTTPException(401, "bad key")


def _sweep_tmp():
    """Drop statement files left behind by a crash. Verdicts are not stored here."""
    if not os.path.isdir(SCAN_TMP):
        return
    cutoff = time.time() - 6 * 3600
    for name in os.listdir(SCAN_TMP):
        path = os.path.join(SCAN_TMP, name)
        try:
            if os.path.getmtime(path) < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


@app.get("/health")
def health():
    return {
        "ok": True, "version": VERSION, "ocr": OCR is not None,
        "ai_reader": vision.enabled(), "model": vision.MODEL() if vision.enabled() else None,
        "job_store": "persistent" if jobs.on_persistent_disk() else "ephemeral",
    }


async def _spill(files: list[UploadFile]) -> tuple[str, list[tuple[str, str]]]:
    """Write uploads to a temp dir and drop the request bytes. One pack is read back when its turn comes."""
    os.makedirs(SCAN_TMP, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="job-", dir=SCAN_TMP)
    paths: list[tuple[str, str]] = []
    total = 0
    try:
        for i, f in enumerate(files[:20]):
            orig = os.path.basename((f.filename or f"file-{i}.pdf").replace("\x00", "")) or f"file-{i}.pdf"
            path = os.path.join(tmp, f"{i:02d}-{orig}")
            size = 0
            with open(path, "wb") as out:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    total += len(chunk)
                    if size > MAX_FILE_MB * 1024 * 1024:
                        raise HTTPException(413, "file too large")
                    if total > MAX_TOTAL_MB * 1024 * 1024:
                        raise HTTPException(413, "too much data")
                    out.write(chunk)
            paths.append((f.filename or "file.pdf", path))
        return tmp, paths
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _scan_paths(paths: list[tuple[str, str]], kw, debug: bool = False) -> dict:
    files = []
    try:
        for name, path in paths:
            with open(path, "rb") as f:
                files.append((name, f.read()))
        return run_scan(files, *kw, debug=debug)
    finally:
        files.clear()
        gc.collect()


def _timeout_result(app_id: str, is_test: bool):
    return {"application_id": app_id, "status": "REVIEW", "outcome": "REVIEW", "message": "Scan timed out; saved for manual review.", "version": VERSION, "is_test": is_test}


def _error_result(app_id: str, is_test: bool):
    return {"application_id": app_id, "status": "REVIEW", "outcome": "REVIEW", "message": "Scanner error; saved for manual review.", "version": VERSION, "is_test": is_test}


def _callback(url: str, result: dict):
    body = json.dumps(result).encode()
    sig = hmac.new(_api_key().encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "x-scanner-signature": sig})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception:
        pass


async def _job(job_id, paths, tmp, kw, callback_url):
    loop = asyncio.get_running_loop()
    try:
        try:
            res = await asyncio.wait_for(loop.run_in_executor(_pool, lambda: _scan_paths(paths, kw)), SCAN_TIMEOUT_S)
        except asyncio.TimeoutError:
            res = _timeout_result(kw[0], kw[5])
        except Exception:
            res = _error_result(kw[0], kw[5])
        res["job_id"] = job_id
        jobs.complete(job_id, res)
        if callback_url:
            await loop.run_in_executor(None, _callback, callback_url, res)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _kw(application_id, business_name, dba, owner_name, today, is_test):
    d = dt.date.fromisoformat(today) if today else None
    return (application_id, business_name, dba, owner_name, d, is_test)


@app.post("/scan", status_code=202)
async def scan(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
               owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), callback_url: str = Form(""),
               x_api_key: str = Header("")):
    _auth(x_api_key)
    tmp, paths = await _spill(files)
    jobs.gc(JOB_TTL_S)
    job_id = uuid.uuid4().hex
    # The id is durable before we return, so a poll cannot 404 just because it arrived early.
    jobs.create(job_id, application_id, is_test)
    asyncio.get_running_loop().create_task(_job(job_id, paths, tmp, _kw(application_id, business_name, dba, owner_name, today, is_test), callback_url))
    return {"job_id": job_id, "state": "running", "poll": f"/scan/{job_id}"}


@app.get("/scan/{job_id}")
def poll(job_id: str, x_api_key: str = Header("")):
    _auth(x_api_key)
    jobs.gc(JOB_TTL_S)
    j = jobs.get(job_id)
    if not j:
        raise HTTPException(404, "unknown or expired job")
    if j["state"] == "running":
        return JSONResponse({"job_id": job_id, "state": "running"}, status_code=202)
    return {"job_id": job_id, "state": "done", "result": j["result"]}


@app.post("/scan/sync")
async def scan_sync(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
                    owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), debug: bool = Form(False), x_api_key: str = Header("")):
    _auth(x_api_key)
    tmp, paths = await _spill(files)
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_pool, lambda: _scan_paths(paths, _kw(application_id, business_name, dba, owner_name, today, is_test), debug)),
            SCAN_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        return _timeout_result(application_id, is_test)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
