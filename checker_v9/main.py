"""Webhook API.

POST /check            start (or re-run) a review for a submission; result is POSTed to the callback URL
GET  /jobs/{job_id}    poll a job
GET  /submissions/{id} current pack + latest result
GET  /health
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import unquote, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import pipeline, store
from .config import settings
from .window import ET, to_et_date

KNOWN = {"submission_id", "business_name", "dba_name", "owner_names", "original_submission_date", "files", "file_urls",
         "callback_url", "upload_url", "reset_files", "remove_files", "force", "wait", "metadata"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    for job in store.unfinished_jobs():      # jobs interrupted by a restart are resumed, not orphaned
        pipeline.submit(job["id"])
    yield


app = FastAPI(title="Bank statement checker", lifespan=lifespan)

from .portal import router as portal_router  # noqa: E402

app.include_router(portal_router)


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _auth(request: Request) -> None:
    secret = settings.webhook_secret
    if not secret:
        return
    given = request.headers.get("x-webhook-secret") or request.query_params.get("key") or ""
    if not hmac.compare_digest(given, secret):
        raise HTTPException(401, "bad or missing webhook secret")


def _as_list(v) -> list:
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return v
    s = str(v).strip()
    if s.startswith("["):
        try:
            return json.loads(s)
        except Exception:
            pass
    return [p.strip() for p in re.split(r"[,\n]+", s) if p.strip()]


def _download(url: str, filename: str | None) -> tuple[str, bytes]:
    if not url.lower().startswith(("http://", "https://")):
        raise HTTPException(400, f"file URL must be http(s): {url[:80]}")
    limit = settings.max_file_mb * 1024 * 1024
    buf = bytearray()
    try:
        with httpx.Client(follow_redirects=True, timeout=120) as c:
            with c.stream("GET", url) as r:
                if r.status_code >= 400:
                    raise HTTPException(422, f"could not download file ({r.status_code}): {url[:120]}")
                cd = r.headers.get("content-disposition", "")
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
                name = filename or (unquote(m.group(1)) if m else None) or os.path.basename(unquote(urlparse(url).path)) or "file"
                for chunk in r.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > limit:
                        raise HTTPException(413, f"file larger than {settings.max_file_mb} MB: {name}")
    except httpx.HTTPError as e:
        raise HTTPException(422, f"could not download file: {url[:120]} ({type(e).__name__})")
    return name, bytes(buf)


@app.get("/health")
def health():
    from . import __version__
    return {"ok": True, "version": __version__, "model": settings.model, "reader_configured": bool(settings.anthropic_api_key)}


@app.post("/check")
async def check(request: Request):
    _auth(request)
    uploads: list[tuple[str, bytes]] = []
    ctype = request.headers.get("content-type", "")
    if "multipart/form-data" in ctype or "application/x-www-form-urlencoded" in ctype:
        form = await request.form()
        body: dict = {}
        for k, v in form.multi_items():
            if hasattr(v, "read"):
                uploads.append((v.filename or "file", await v.read()))
            elif k in body:
                body[k] = _as_list(body[k]) + [v]
            else:
                body[k] = v
    else:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "body must be JSON or multipart form data")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")

    sid = str(body.get("submission_id") or "").strip()
    if not sid:
        raise HTTPException(400, "submission_id is required")

    owners = [str(o) for o in _as_list(body.get("owner_names"))]
    application = {
        "business_name": str(body.get("business_name") or "").strip(),
        "dba_name": str(body.get("dba_name") or "").strip(),
        "owner_names": owners,
        "upload_url": str(body.get("upload_url") or "").strip(),
    }
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    metadata.update({k: v for k, v in body.items() if k not in KNOWN})   # echo CRM ids etc. back untouched

    existing = store.get_submission(sid)
    if existing is None and not application["business_name"]:
        raise HTTPException(400, "business_name is required the first time a submission is sent")
    if existing is None:
        if body.get("original_submission_date"):
            try:
                orig, source = to_et_date(body["original_submission_date"]).isoformat(), "provided"
            except Exception:
                raise HTTPException(400, "original_submission_date must be an ISO date or datetime")
        else:
            orig, source = datetime.now(ET).date().isoformat(), "first received by checker"
    else:
        orig, source = existing["original_submission_date"], existing["date_source"]
    sub = store.upsert_submission(sid, application, orig, source, metadata)

    # ---- files: new ones are ADDED to the retained pack; the whole pack is always re-read
    if _truthy(body.get("reset_files", "")):
        store.deactivate_files(sid)
    removed = [str(x) for x in _as_list(body.get("remove_files"))]
    if removed:
        store.deactivate_files(sid, removed)
    for item in _as_list(body.get("files")) + _as_list(body.get("file_urls")):
        if isinstance(item, dict):
            url, fname = item.get("url"), item.get("filename")
        else:
            url, fname = str(item), None
        if url:
            uploads.append(await run_in_threadpool(_download, url, fname))
    for name, data in uploads:
        if not data:
            continue
        if len(data) > settings.max_file_mb * 1024 * 1024:
            raise HTTPException(413, f"file larger than {settings.max_file_mb} MB: {name}")
        store.add_file(sid, hashlib.sha256(data).hexdigest(), name, data)   # identical bytes are stored once

    files = store.active_files(sid)
    if not files:
        raise HTTPException(400, "no files in this submission's pack")

    ph = pipeline.pack_hash(sub, files)
    callback_url = str(body.get("callback_url") or "").strip()
    job = None if _truthy(body.get("force", "")) else store.find_job(sid, ph)
    reused = job is not None
    if job is None:
        job = store.create_job(sid, ph, callback_url)
        pipeline.submit(job["id"])
    elif job["status"] == "done" and (callback_url or settings.callback_url):
        # Same pack sent again: no second paid review, just re-deliver the saved result.
        if callback_url:
            store.update_job(job["id"], callback_url=callback_url)
        pipeline.pool().submit(pipeline.send_callback, job["id"])

    if _truthy(body.get("wait", "")) or _truthy(request.query_params.get("wait", "")):
        deadline = time.time() + settings.wait_timeout
        while time.time() < deadline:
            j = await run_in_threadpool(store.get_job, job["id"])
            if j["status"] == "done":
                return JSONResponse(j["result"])
            await run_in_threadpool(time.sleep, 0.5)

    j = store.get_job(job["id"])
    if j["status"] == "done":
        return JSONResponse(j["result"])
    return JSONResponse(
        {"job_id": job["id"], "submission_id": sid, "status": j["status"], "duplicate_of_existing_job": reused,
         "pack_file_count": len(files), "status_url": f"/jobs/{job['id']}"},
        status_code=202,
    )


@app.get("/jobs/{job_id}")
def job_status(job_id: str, request: Request):
    _auth(request)
    j = store.get_job(job_id)
    if not j:
        raise HTTPException(404, "unknown job")
    return {"job_id": j["id"], "submission_id": j["submission_id"], "status": j["status"],
            "callback_status": j["callback_status"], "result": j["result"]}


@app.get("/submissions/{sid}")
def submission(sid: str, request: Request):
    _auth(request)
    sub = store.get_submission(sid)
    if not sub:
        raise HTTPException(404, "unknown submission")
    files = store.active_files(sid)
    job = store.find_job(sid, pipeline.pack_hash(sub, files)) if files else None
    return {
        "submission_id": sid, "application": sub["application"],
        "original_submission_date": sub["original_submission_date"], "date_source": sub["date_source"],
        "files": [{"sha256": f["sha256"], "filename": f["filename"], "size": f["size"]} for f in files],
        "latest_job": None if not job else {"job_id": job["id"], "status": job["status"], "result": job["result"]},
    }


@app.post("/decide")
async def decide_by_reply(request: Request):
    """Decide a held pack from a text reply (APPROVE / DENY), posted by Zapier or GoHighLevel."""
    _auth(request)
    from .portal import _apply
    try:
        body = await request.json()
    except Exception:
        body = dict(await request.form())
    sid = str(body.get("submission_id") or "").strip()
    word = str(body.get("reply") or body.get("action") or "").strip().lower().strip(".! ")
    action = {"approve": "approve", "approved": "approve", "yes": "approve", "y": "approve",
              "deny": "reject", "denied": "reject", "reject": "reject", "no": "reject", "n": "reject"}.get(word)
    if not sid:
        raise HTTPException(400, "submission_id is required")
    if action is None:
        raise HTTPException(400, "reply must be APPROVE or DENY")
    job = store.latest_job(sid)
    if not job:
        raise HTTPException(404, "unknown submission")
    r = _apply(job["id"], action, str(body.get("note") or "").strip())
    return {"submission_id": sid, "outcome": r["outcome"], "deliver_full_pack": r["deliver_full_pack"]}
