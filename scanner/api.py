from __future__ import annotations
import asyncio
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from . import VERSION
from .service import run_scan, review_result, OCR
from . import vision, verified_backup

app = FastAPI(title="BTC statement scanner", version=VERSION)
API_KEY = os.environ.get("SCANNER_API_KEY", "")
# A normal 1-4 file pack fits comfortably; excessive scanner requests fail neutrally.
MAX_FILE_MB = 25
MAX_TOTAL_MB = 50
MAX_FILES = 20
try:
    SCAN_TIMEOUT_S = min(135, max(5, int(os.environ.get("SCAN_TIMEOUT_S", "130"))))
except ValueError:
    SCAN_TIMEOUT_S = 130
JOB_TTL_S = 3600
MAX_PENDING = 2  # one active plus one waiting; no unbounded retained upload queue
_pool = ThreadPoolExecutor(max_workers=1)
_lane = asyncio.Semaphore(1)
_pending = 0
_jobs: dict[str, dict] = {}  # results only; no persistent uploaded documents
_tasks = set()


def _auth(k: str):
    if not API_KEY or not hmac.compare_digest(k or "", API_KEY):
        raise HTTPException(401, "bad key")


def _gc():
    now = time.time()
    for k in [k for k, v in _jobs.items() if v["state"] == "done" and now - v["t"] > JOB_TTL_S]:
        _jobs.pop(k, None)


@app.get("/health")
def health():
    return {"ok": True, "version": VERSION, "ocr": OCR is not None,
            "ai_reader": vision.enabled(), "model": vision.MODEL() if vision.enabled() else None,
            "verified_backup": verified_backup.enabled()}


def _reserve() -> bool:
    global _pending
    if _pending >= MAX_PENDING:
        return False
    _pending += 1
    return True


def _release():
    global _pending
    _pending = max(0, _pending - 1)


async def _read(files: list[UploadFile]):
    blobs, total = [], 0
    if len(files) > MAX_FILES:
        raise HTTPException(413, "too many files; split the pack into smaller uploads")
    try:
        for f in files:
            data = bytearray()
            while True:
                chunk = await f.read(1024 * 1024)
                if not chunk:
                    break
                data.extend(chunk)
                total += len(chunk)
                if len(data) > MAX_FILE_MB * 1024 * 1024:
                    raise HTTPException(413, "file too large for scanner; use a smaller PDF or clear photos")
                if total > MAX_TOTAL_MB * 1024 * 1024:
                    raise HTTPException(413, "pack too large for scanner; use smaller statement files")
            blobs.append((f.filename or "file.pdf", bytes(data)))
        return blobs
    finally:
        for f in files:
            await f.close()


def _timeout_result(app_id: str, is_test: bool):
    return review_result(app_id, is_test, "Scan timed out; saved for manual review.", "scan_timeout")


def _validate_callback(url: str):
    if not url:
        return
    p = urllib.parse.urlsplit(url)
    allowed = {h.strip().lower() for h in os.environ.get("SCANNER_CALLBACK_HOSTS", "").split(",") if h.strip()}
    try:
        port = p.port
    except ValueError:
        raise HTTPException(422, "invalid callback URL")
    if p.scheme != "https" or not p.hostname or p.hostname.lower() not in allowed or port not in (None, 443) or p.username or p.password or p.fragment:
        raise HTTPException(422, "callback host not allowed")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _callback(url: str, result: dict):
    if result.get("is_test"):
        return
    body = json.dumps(result, allow_nan=False).encode()
    sig = hmac.new(API_KEY.encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "x-scanner-signature": sig})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as response:
            response.read(1024)
    except Exception:
        pass


async def _execute(blobs, kw, deadline, job_id=None, debug=False):
    """A timed-out HTTP waiter never clears bytes still owned by a reader thread."""
    loop = asyncio.get_running_loop()
    try:
        wait = max(0.001, deadline - time.monotonic())
        await asyncio.wait_for(_lane.acquire(), wait)
    except asyncio.TimeoutError:
        blobs.clear()
        _release()
        return _timeout_result(kw[0], kw[5])
    if job_id and job_id in _jobs:
        _jobs[job_id]["state"] = "running"

    latest = []
    def preserve(result):
        latest[:] = [result]

    def work():
        try:
            return run_scan(blobs, *kw, debug=debug, deadline=deadline, progress=preserve)
        finally:
            blobs.clear()

    future = loop.run_in_executor(_pool, work)
    def finished(_):
        _lane.release()
        _release()
    future.add_done_callback(finished)
    try:
        return await asyncio.wait_for(asyncio.shield(future), max(0.001, deadline - time.monotonic()))
    except asyncio.TimeoutError:
        return latest[0] if latest else _timeout_result(kw[0], kw[5])
    except Exception as error:
        return review_result(kw[0], kw[5], error=type(error).__name__)


async def _job(job_id, blobs, kw, callback_url, deadline):
    try:
        res = await _execute(blobs, kw, deadline, job_id)
    except Exception as error:
        res = review_result(kw[0], kw[5], error=type(error).__name__)
    res["job_id"] = job_id
    _jobs[job_id] = {"state": "done", "result": res, "t": time.time()}
    if callback_url and not kw[5]:
        await asyncio.get_running_loop().run_in_executor(None, _callback, callback_url, res)


def _kw(application_id, business_name, dba, owner_name, today, is_test):
    try:
        date = dt.date.fromisoformat(today) if today else None
    except ValueError:
        raise HTTPException(422, "today must be YYYY-MM-DD")
    return (application_id, business_name, dba, owner_name, date, is_test)


@app.post("/scan", status_code=202)
async def scan(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
               owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), callback_url: str = Form(""),
               x_api_key: str = Header("")):
    _auth(x_api_key)
    kw = _kw(application_id, business_name, dba, owner_name, today, is_test)
    _validate_callback(callback_url)
    _gc()
    job_id = uuid.uuid4().hex
    if not _reserve():
        res = review_result(application_id, is_test, "Scanner is busy; documents received for manual review.", "scanner_busy", job_id=job_id)
        _jobs[job_id] = {"state": "done", "result": res, "t": time.time()}
        return {"job_id": job_id, "state": "done", "poll": f"/scan/{job_id}"}
    deadline = time.monotonic() + SCAN_TIMEOUT_S
    try:
        blobs = await _read(files)
    except BaseException:
        _release()
        raise
    _jobs[job_id] = {"state": "queued", "t": time.time()}
    task = asyncio.get_running_loop().create_task(_job(job_id, blobs, kw, callback_url, deadline))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"job_id": job_id, "state": "queued", "poll": f"/scan/{job_id}"}


@app.get("/scan/{job_id}")
def poll(job_id: str, x_api_key: str = Header("")):
    _auth(x_api_key)
    _gc()
    j = _jobs.get(job_id)
    if not j:
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise HTTPException(404, "unknown job")
        # Render's ephemeral filesystem cannot provide durable jobs across deploys.
        # Return a recoverable neutral result instead of an unexpected 404 to the site.
        return {"job_id": job_id, "state": "done", "result": review_result(error="job_unavailable", message="Scan interrupted or expired; documents received for manual review.", job_id=job_id)}
    if j["state"] != "done":
        return JSONResponse({"job_id": job_id, "state": j["state"]}, status_code=202)
    return {"job_id": job_id, "state": "done", "result": j["result"]}


@app.post("/scan/sync")
async def scan_sync(files: list[UploadFile] = File(...), application_id: str = Form(""), business_name: str = Form(""), dba: str = Form(""),
                    owner_name: str = Form(""), today: str = Form(""), is_test: bool = Form(False), debug: bool = Form(False), x_api_key: str = Header("")):
    _auth(x_api_key)
    kw = _kw(application_id, business_name, dba, owner_name, today, is_test)
    if not _reserve():
        return review_result(application_id, is_test, "Scanner is busy; documents received for manual review.", "scanner_busy")
    deadline = time.monotonic() + SCAN_TIMEOUT_S
    try:
        blobs = await _read(files)
    except BaseException:
        _release()
        raise
    return await _execute(blobs, kw, deadline, debug=debug)
