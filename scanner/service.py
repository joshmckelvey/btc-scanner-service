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


def _safety(dec, months):
    """Never FAIL on a shaky read. A FAIL needs numbers that tie to the printed balances; an implausibly low business average,
    or an AI-read month that does not reconcile, goes to a person (REVIEW). Business rules in rules.py are unchanged."""
    if dec.status != "FAIL":
        return dec
    req = set(dec.detail.get("months_found", []))
    used = [m for m in months if m.month in req]
    shaky = [m for m in used if "read by AI reader" in m.notes and m.confidence < 0.9]
    avg = dec.detail.get("avg_monthly_deposits")
    reason = None
    if shaky:
        reason = "AI-read numbers did not reconcile with the printed balances"
    elif dec.outcome == "DNQ_LOW_REV" and avg is not None and avg < 1000:
        reason = f"average ${avg:,.0f} looks implausibly low for a business"
    elif dec.outcome == "DNQ_PERSONAL_BANK" and avg is not None and avg < 1000:
        reason = "very low numbers; account type not reliable"
    if reason:
        d = dict(dec.detail); d["would_have_been"] = dec.outcome
        return type(dec)("REVIEW", "REVIEW", f"Needs a person: {reason}.", detail=d)
    return dec


def next_screen(dec):
    """Which screen Manus should show the merchant, with plain-language text."""
    o = dec.outcome
    miss = dec.detail.get("months_missing", [])
    if o == "PASS":
        note = (" (we noticed " + ", ".join(month_label(m) for m in miss) + " was not included, which is fine)") if miss else ""
        return "pass", "Thank you, your statements look good" + note + ". Your application is moving to review."
    if o == "MISSING_ITEMS":
        return "missing_months", "We still need: " + ", ".join(month_label(m) + " statement" for m in miss) + ". Please upload them to continue."
    if o == "DNQ_PERSONAL_BANK":
        return "not_business", "These look like personal account statements. Please upload statements from your business bank account (or one showing your business name or DBA)."
    if o == "DNQ_LOW_REV":
        return "under_5k", "Based on these statements, average monthly deposits are under our $5,000 minimum, so we cannot move forward right now."
    if o == "DNQ_NEG_DAYS":
        return "negative_days", "Based on these statements, the account shows too many negative-balance days for us to move forward right now."
    if not dec.detail.get("months_found") or dec.message.startswith("Could not read"):
        return "unreadable", "We couldn't read this as a bank statement. Please upload your business bank statements as PDFs or clear photos."
    return "review", "Thank you, we received your documents. A team member will review them and follow up."


def run_scan(files: list[tuple[str, bytes]], application_id: str = "", business_name: str = "", dba: str = "",
             owner_name: str = "", today: dt.date | None = None, test: bool = False, debug: bool = False) -> dict:
    t0 = time.time()
    today = today or dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date()
    from .rules import norm_name
    own = norm_name(owner_name)
    # a "business name" that is just the owner's own name proves nothing about a personal account
    names = [n for n in (business_name, dba) if n and n.strip() and norm_name(n) != own]
    try:
        months, notes, unreadable, found, usage = scan_files(files, names, OCR)
        dec = decide(months, today, names, unreadable, found)
        dec = _safety(dec, months)
    except Exception as e:  # never raise to the site: fall back to REVIEW
        return {"application_id": application_id, "status": "REVIEW", "outcome": "REVIEW", "message": "Scanner error; saved for manual review.",
                "error": type(e).__name__, "elapsed_ms": int((time.time() - t0) * 1000), "peak_rss_mb": peak_rss_mb(),
                "version": VERSION, "is_test": test}
    screen, screen_msg = next_screen(dec)
    rows = []
    for m in sorted(months, key=lambda r: (r.month, -r.confidence)):
        rows.append({"month": m.month, "label": month_label(m.month), "gross_deposits": m.gross_deposits, "deposit_count": m.deposit_count,
                     "negative_days": m.negative_days, "negative_days_complete": m.negative_days_complete, "confidence": m.confidence,
                     "bank": m.bank, "account_last4": m.last4, "account_type": m.account_type, "name_match": m.holder_text_match, "notes": m.notes})
    return {
        "application_id": application_id, "status": dec.status, "outcome": dec.outcome, "message": dec.message,
        "next_screen": screen, "screen_message": screen_msg,
        "missing_items": dec.missing_items, "missing_items_text": ", ".join(dec.missing_items), **dec.detail,
        "dba_check": dec.detail.get("business_name_match"), "months": rows, "file_notes": notes, "unreadable_files": unreadable,
        "ocr_available": OCR is not None, "elapsed_ms": int((time.time() - t0) * 1000), "peak_rss_mb": peak_rss_mb(),
        "version": VERSION, "is_test": test, "window_today": today.isoformat(), "ai_usage": (usage if debug or not usage else {k: v for k, v in usage.items() if k not in ("raw", "files")}),
    }
