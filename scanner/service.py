from __future__ import annotations
import datetime as dt
import os
import resource
import time

from . import VERSION
from .extract import scan_files
from .rules import decide, month_label, required_months

try:  # optional OCR, present in the Docker image
    import pytesseract
    from PIL import Image
    import io, shutil

    def _ocr(png: bytes) -> str:
        return pytesseract.image_to_string(Image.open(io.BytesIO(png)))
    OCR = _ocr if shutil.which("tesseract") else None
except Exception:  # pragma: no cover
    OCR = None


def peak_rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def run_scan(files: list[tuple[str, bytes]], application_id: str = "", business_name: str = "", dba: str = "",
             owner_name: str = "", today: dt.date | None = None, test: bool = False) -> dict:
    t0 = time.time()
    today = today or dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date()
    from .rules import norm_name
    own = norm_name(owner_name)
    # a "business name" that is just the owner's own name proves nothing about a personal account
    names = [n for n in (business_name, dba) if n and n.strip() and norm_name(n) != own]
    try:
        months, notes, unreadable, found, usage = scan_files(files, names, OCR)
        dec = decide(months, today, names, unreadable, found)
    except Exception as e:  # never raise to the site: fall back to REVIEW
        return {"application_id": application_id, "status": "REVIEW", "outcome": "REVIEW", "message": "Scanner error; saved for manual review.",
                "error": type(e).__name__, "elapsed_ms": int((time.time() - t0) * 1000), "peak_rss_mb": peak_rss_mb(),
                "version": VERSION, "is_test": test}
    rows = []
    for m in sorted(months, key=lambda r: (r.month, -r.confidence)):
        rows.append({"month": m.month, "label": month_label(m.month), "gross_deposits": m.gross_deposits, "deposit_count": m.deposit_count,
                     "negative_days": m.negative_days, "negative_days_complete": m.negative_days_complete, "confidence": m.confidence,
                     "bank": m.bank, "account_last4": m.last4, "account_type": m.account_type, "name_match": m.holder_text_match, "notes": m.notes})
    return {
        "application_id": application_id, "status": dec.status, "outcome": dec.outcome, "message": dec.message,
        "missing_items": dec.missing_items, "missing_items_text": ", ".join(dec.missing_items), **dec.detail,
        "dba_check": dec.detail.get("business_name_match"), "months": rows, "file_notes": notes, "unreadable_files": unreadable,
        "ocr_available": OCR is not None, "elapsed_ms": int((time.time() - t0) * 1000), "peak_rss_mb": peak_rss_mb(),
        "version": VERSION, "is_test": test, "window_today": today.isoformat(), "ai_usage": usage,
    }
