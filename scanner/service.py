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


def next_screen(dec, notes=()):
    """Which screen Manus should show the merchant, with a personalized plain-language message."""
    o = dec.outcome
    d = dec.detail
    miss = d.get("months_missing", [])
    bad = [n.split(":")[0] for n in notes if "not read as a bank statement" in n or "could not be opened" in n
           or "password protected" in n or "unsupported file type" in n]
    if o == "PASS":
        note = (" Note: the " + ", ".join(month_label(m) for m in miss) + " statement was not included, which is fine.") if miss else ""
        return "pass", "Thank you, your bank statements look good." + note + " Your application is moving to review."
    if o == "MISSING_ITEMS":
        found = d.get("months_found", [])
        have = (" We received " + ", ".join(month_label(m) for m in found) + ".") if found else ""
        return "missing_months", ("To continue we still need your " + ", ".join(month_label(m) for m in miss) + " bank statement"
                                  + ("s" if len(miss) > 1 else "") + "." + have
                                  + ((" We couldn't read " + ", ".join(dict.fromkeys(bad)) + " as a bank statement.") if bad else "")
                                  + " Please upload them to continue.")
    if o == "DNQ_PERSONAL_BANK":
        return "not_business", ("Thank you for applying. These statements are from a personal bank account with no business name or DBA on it, "
                                "and we can only fund businesses with a business account. We aren't able to move forward, and we won't contact you further.")
    if o == "DNQ_LOW_REV":
        return "under_5k", (f"Thank you for applying. Your average monthly deposits over these statements are about ${d.get('avg_monthly_deposits', 0):,.0f}, "
                            "which is under our $5,000 minimum. We aren't able to move forward, and we won't contact you further.")
    if o == "DNQ_NEG_DAYS":
        return "negative_days", (f"Thank you for applying. These statements show {d.get('negative_days_total')} days with a negative balance, "
                                 "and our limit is under 10. We aren't able to move forward, and we won't contact you further.")
    if not d.get("months_found") or dec.message.startswith("Could not read"):
        which = (" These file(s) could not be read: " + ", ".join(dict.fromkeys(bad)) + ".") if bad else ""
        return "unreadable", ("We couldn't read this as a bank statement." + which +
                              " Please upload your business bank statements as PDFs or clear photos.")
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
    screen, screen_msg = next_screen(dec, notes)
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
