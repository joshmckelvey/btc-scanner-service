"""Runs one review of the ENTIRE current pack and sends the result back."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import httpx

from . import extract, store
from .config import settings
from .decide import decide  # noqa: F401  (kept for callers that want the rule-based result only)
from .judge import decide_with_judgement
from .ledger import build_accounts, normalize_section
from .pdfinfo import inspect_pdf, sniff
from .window import ET, review_window, to_et_date

log = logging.getLogger("checker")
_pool: ThreadPoolExecutor | None = None


def pool() -> ThreadPoolExecutor:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=settings.workers, thread_name_prefix="review")
    return _pool


def pack_hash(sub: dict, files: list[dict]) -> str:
    key = json.dumps([sorted(f["sha256"] for f in files), sub["application"], sub["original_submission_date"],
                      extract.PROMPT_VERSION, settings.model, settings.min_avg_deposits, settings.max_avg_negative_days,
                      settings.require_pdf], sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()


def _bad_sections(reading: dict) -> int:
    return sum(1 for s in reading.get("sections") or []
               if normalize_section(s, "x", "x", 0)["reconciled"] is False)


def read_file(f: dict, application: dict) -> dict:
    """Open one stored file and return its file-level status plus the page reading."""
    info = {"file_id": f["sha256"], "filename": f["filename"], "extraction": {"pages": [], "accounts": [], "sections": []}}
    with open(store.file_path(f["sha256"]), "rb") as fh:
        data = fh.read()
    kind = sniff(data)
    if kind == "image":
        return {**info, "status": "image"}
    if kind != "pdf":
        return {**info, "status": "unsupported"}
    meta = inspect_pdf(data)
    if not meta["ok"]:
        return {**info, "status": meta["problem"]}
    info["pages"] = meta["pages"]

    key = hashlib.sha256((extract.PROMPT_VERSION + settings.model + extract.application_key(application)).encode()).hexdigest()
    reading = store.get_reading(f["sha256"], key)
    if reading is None:
        try:
            reading = extract.extract_pdf(data, f["filename"], meta["pages"], application)
            if _bad_sections(reading):
                # Numbers that don't reconcile get one fresh, finer-grained read before anything is concluded.
                second = extract.extract_pdf(data, f["filename"], meta["pages"], application,
                                             _depth_chunk=max(2, settings.chunk_pages // 3))
                if _bad_sections(second) < _bad_sections(reading):
                    reading = second
        except extract.ExtractionError as e:
            return {**info, "status": "reader_error", "error": str(e)[:300]}
        store.save_reading(f["sha256"], key, reading)
    return {**info, "status": "read", "extraction": reading}


def review(submission_id: str) -> dict:
    sub = store.get_submission(submission_id)
    files = store.active_files(submission_id)
    application = sub["application"]
    submitted = to_et_date(sub["original_submission_date"])
    window = review_window(submitted, settings.grace_last_day)
    window["submitted"] = submitted

    # Files are read at the same time; map() returns them in the original order, so the
    # result is identical to reading one by one. Pages inside a file are still read in order.
    if len(files) > 1 and settings.read_concurrency > 1:
        with ThreadPoolExecutor(max_workers=min(settings.read_concurrency, len(files)), thread_name_prefix="read") as ex:
            infos = list(ex.map(lambda f: read_file(f, application), files))
    else:
        infos = [read_file(f, application) for f in files]
    accounts = build_accounts([i for i in infos if i["status"] == "read"], application, settings.name_match_threshold)
    result = decide_with_judgement(infos, accounts, window, application, settings)
    result["window"]["date_source"] = sub["date_source"]
    return result


def run_job(job_id: str) -> None:
    job = store.get_job(job_id)
    if job is None or job["status"] == "done":
        return
    store.update_job(job_id, status="running")
    sub = store.get_submission(job["submission_id"])
    try:
        result = review(job["submission_id"])
        # A dropped connection is retried on its own (only the failed files are re-read) before anyone is asked.
        tries = 0
        while tries < settings.reader_retries and any(f["status"] == "reader_error" for f in result.get("files", [])):
            time.sleep(settings.retry_delay)
            tries += 1
            result = review(job["submission_id"])
    except Exception as e:  # anything unexpected is OUR failure, never a decline
        log.exception("job %s failed", job_id)
        result = {
            "outcome": "needs_review",
            "reason": f"The review could not be completed because of a technical error ({type(e).__name__}). "
                      "This is not a finding about the applicant.",
            "applicant_message": "Thanks — we received your bank statements and our review is still in progress. "
                                 "No action is needed from you right now.",
            "deliver_full_pack": False, "required_corrections": [], "optional_corrections": [],
            "failed_requirements": [], "technical_problems": [str(e)[:300]],
        }
        result["review"] = {"held": True, "kind": "technical", "reason": result["reason"]}
    payload = {
        "job_id": job_id,
        "submission_id": job["submission_id"],
        "business_name": sub["application"].get("business_name"),
        "reviewed_at": datetime.now(ET).isoformat(timespec="seconds"),
        "pack_file_count": len(store.active_files(job["submission_id"])),
        **result,
        "metadata": sub["metadata"],
    }
    if (payload.get("review") or {}).get("held"):
        from .links import review_url
        payload["review"]["url"] = review_url(job_id)      # one-click link for the reviewer's email
        payload["review"]["text_summary"] = text_summary(payload)
    store.update_job(job_id, status="done", result=payload)
    send_callback(job_id)


def send_callback(job_id: str) -> None:
    job = store.get_job(job_id)
    url = job["callback_url"] or settings.callback_url
    if not url:
        store.update_job(job_id, callback_status="no callback url")
        return
    headers = {"Content-Type": "application/json"}
    if settings.callback_secret:
        headers["X-Webhook-Secret"] = settings.callback_secret
    status = "failed"
    for attempt in range(5):
        try:
            r = httpx.post(url, json=job["result"], headers=headers, timeout=30)
            if r.status_code < 300:
                status = f"delivered ({r.status_code})"
                break
            status = f"failed ({r.status_code})"
        except Exception as e:
            status = f"failed ({type(e).__name__})"
        time.sleep(min(60, 3 * 2 ** attempt))
    store.update_job(job_id, callback_status=status)


def submit(job_id: str) -> None:
    pool().submit(run_job, job_id)


def text_summary(r: dict) -> str:
    """A text-message-sized brief for the reviewer: what was found and the one judgement call needed."""
    biz = (r.get("business_name") or "Applicant")[:40]
    kind = (r.get("review") or {}).get("kind")
    av = r.get("averages") or {}
    acct = r.get("account") or {}
    if kind == "ownership" and av.get("avg_monthly_deposits") is not None:
        owner = ", ".join(acct.get("holder_names") or [])[:60] or "a different name"
        body = (f"{biz}: {len(av['months_used'])} months complete, avg deposits ${av['avg_monthly_deposits']:,.0f}, "
                f"avg negative days {av['avg_negative_days_max']:.1f}. Passes, but the account is under {owner}. Same business?")
    elif kind == "technical":
        body = f"{biz}: statements could not be read after retries (our side, not the merchant). Figures are NOT verified."
    else:
        body = f"{biz}: all months supplied but the figures could not be verified from the statements."
    return body[:290] + " Reply APPROVE or DENY."
