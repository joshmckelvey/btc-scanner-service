from __future__ import annotations
import datetime as dt
import os
import resource
import time
from zoneinfo import ZoneInfo

from . import VERSION
from .budget import check, remaining, request_budget
from .extract import scan_files
from .rules import decide, month_label, resolve_months

try:  # optional OCR, present in the Docker image
    import pytesseract
    from PIL import Image
    import io, shutil

    def _ocr(png: bytes) -> str:
        check()
        with Image.open(io.BytesIO(png)) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError("image exceeds safe OCR size")
            image.thumbnail((2200, 2200))
            return pytesseract.image_to_string(image, timeout=max(0.1, min(6.0, remaining())))
    OCR = _ocr if shutil.which("tesseract") else None
except Exception:  # pragma: no cover
    OCR = None


def peak_rss_mb() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def _safety(dec, months, notes=()):
    """Neither PASS nor FAIL can be based on weak AI financial evidence."""
    if dec.status not in ("PASS", "FAIL"):
        return dec
    req = set(dec.detail.get("months_found", []))
    resolved, _ = resolve_months(months)
    used = [m for ym, m in resolved.items() if ym in req]
    shaky = [m for m in used if "read by AI reader" in m.notes and (m.confidence < 0.9 or m.financial_reconciled is not True)]
    avg = dec.detail.get("avg_monthly_deposits")
    reason = None
    if any(note.startswith("Reader coverage incomplete: ") for note in notes):
        reason = "not all supplied pages could be read within the reader limits"
    elif shaky:
        reason = "AI-read numbers did not reconcile with the printed balances"
    elif dec.outcome == "DNQ_LOW_REV" and avg is not None and avg < 1000:
        reason = f"average ${avg:,.0f} looks implausibly low for a business"
    elif dec.outcome == "DNQ_PERSONAL_BANK" and avg is not None and avg < 1000:
        reason = "very low numbers; account type not reliable"
    if reason:
        d = dict(dec.detail); d["would_have_been"] = dec.outcome
        return type(dec)("REVIEW", "REVIEW", f"Needs a person: {reason}.", detail=d)
    return dec



def _month_span(yms):
    """Format YYYY-MM list as 'June-September 2026' or 'June 2026, August 2026'."""
    if not yms:
        return ""
    ys = sorted(set(yms))
    def lab(ym, with_year=True):
        y, m = ym.split("-")
        name = dt.date(int(y), int(m), 1).strftime("%B")
        return f"{name} {y}" if with_year else name
    # one contiguous run, same year -> June-September 2026; two items -> June and July 2026
    contig, y0 = True, ys[0][:4]
    for i in range(1, len(ys)):
        y, m = map(int, ys[i].split("-"))
        py, pm = map(int, ys[i-1].split("-"))
        if (y, m) != (py + (pm == 12), 1 if pm == 12 else pm + 1) or str(y) != y0:
            contig = False
            break
    if len(ys) == 1:
        return lab(ys[0])
    if contig and all(ym.startswith(y0) for ym in ys):
        a, b = lab(ys[0], False), lab(ys[-1], False)
        return f"{a}-{b} {y0}" if len(ys) > 2 else f"{a} and {b} {y0}"
    if len(ys) == 2:
        return lab(ys[0]) + " and " + lab(ys[1])
    return ", ".join(lab(ym) for ym in ys[:-1]) + " and " + lab(ys[-1])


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
        uploaded = d.get("months_uploaded") or d.get("months_found") or []
        you = f"You uploaded {_month_span(uploaded)}. " if uploaded else ""
        need = f"We still need {_month_span(miss)}."
        badn = (" We couldn't read " + ", ".join(dict.fromkeys(bad)) + " as a bank statement.") if bad else ""
        return "missing_months", you + need + badn + " Please upload them to continue."
    if o == "DNQ_PERSONAL_BANK":
        return "not_business", ("Unfortunately, we can't help you right now. These statements are from a personal bank account "
                                "with no business name or DBA on it, and we can only fund a business account.")
    if o == "DNQ_LOW_REV":
        return "under_5k", "Unfortunately, we can't help you right now. Our minimum for business financing is $5,000 in monthly revenue."
    if o == "DNQ_NEG_DAYS":
        return "negative_days", ("Unfortunately, we can't help you right now. Your statements show an average of more than 15 "
                                 "negative-balance days per month. The average must be no more than 15.")
    if d.get("native_reader_incomplete"):
        return "review", "Thank you, we received your documents. A team member will review them and follow up."
    reader_failed = any(any(word in str(note).lower() for word in ("timeout", "deadline", "ocr off", "ocr unavailable", "reader failed")) for note in notes)
    if reader_failed and not d.get("months_found"):
        return "review", "Thank you, we received your documents. A team member will review them and follow up."
    if not d.get("months_found") or dec.message.startswith("Could not read"):
        which = (" These file(s) could not be read: " + ", ".join(dict.fromkeys(bad)) + ".") if bad else ""
        return "unreadable", ("We couldn't read this as a bank statement." + which +
                              " Please upload your business bank statements as PDFs or clear photos.")
    return "review", "Thank you, we received your documents. A team member will review them and follow up."


def evidence_rows(months):
    def label(month):
        try:
            return month_label(month)
        except (ValueError, TypeError, AttributeError):
            return "Unconfirmed statement period"
    return [{"month": m.month, "label": label(m.month), "gross_deposits": m.gross_deposits,
             "deposit_count": m.deposit_count, "negative_days": m.negative_days,
             "negative_days_complete": m.negative_days_complete, "confidence": m.confidence,
             "bank": m.bank, "account_last4": m.last4, "account_type": m.account_type,
             "name_match": m.holder_text_match, "notes": list(m.notes),
             "period_start": m.period_start, "period_end": m.period_end, "source_file": m.source_file,
             "financial_reconciled": m.financial_reconciled,
             "negative_days_verified_minimum": m.negative_days_verified_minimum,
             "printed_primary": m.printed_primary, "activity_verified": m.activity_verified,
             "beginning_balance": m.beginning_balance, "ending_balance": m.ending_balance,
             "native_combined": m.native_combined,
             "native_periods_complete": getattr(m, "native_periods_complete", False) is True}
            for m in sorted(months, key=lambda r: (r.month, -r.confidence))]


def run_scan(files: list[tuple[str, bytes]], application_id: str = "", business_name: str = "", dba: str = "",
             owner_name: str = "", today: dt.date | None = None, test: bool = False, debug: bool = False,
             deadline: float | None = None, progress=None) -> dict:
    t0 = time.time()
    today = today or dt.datetime.now(ZoneInfo("America/New_York")).date()
    from .rules import norm_name
    own = norm_name(owner_name)
    # a "business name" that is just the owner's own name proves nothing about a personal account
    names = [n for n in (business_name, dba) if n and n.strip() and norm_name(n) != own]
    def checkpoint(months, notes, unreadable, found, usage):
        # Publish a fresh JSON-shaped snapshot; subsequent worker merges cannot
        # mutate it. An outer deadline always returns REVIEW, never partial PASS.
        dec = decide(months, today, names, unreadable, found)
        result = review_result(application_id, test, "Scan timed out; readable evidence preserved for manual review.", "scan_timeout")
        result.update(dec.detail)
        result.update(months=evidence_rows(months), file_notes=list(notes), unreadable_files=unreadable,
                      partial_result=True, months_uploaded=sorted({m.month for m in months if m.gross_deposits is not None and m.confidence >= .6}))
        progress(result)
    try:
        with request_budget(120.0, deadline):
            if progress is None:
                months, notes, unreadable, found, usage = scan_files(files, names, OCR)
            else:
                months, notes, unreadable, found, usage = scan_files(files, names, OCR, progress=checkpoint)
        dec = decide(months, today, names, unreadable, found)
        uploaded = sorted({m.month for m in months if m.gross_deposits is not None and m.confidence >= 0.6})
        dec.detail["months_uploaded"] = uploaded
        dec = _safety(dec, months, notes)
    except Exception as e:  # never raise to the site: fall back to REVIEW
        return review_result(application_id, test, "Scanner error; saved for manual review.", type(e).__name__,
                             elapsed_ms=int((time.time() - t0) * 1000))
    screen, screen_msg = next_screen(dec, notes)
    rows = evidence_rows(months)
    return {
        "application_id": application_id, "status": dec.status, "outcome": dec.outcome, "message": dec.message,
        "next_screen": screen, "screen_message": screen_msg,
        "missing_items": dec.missing_items, "missing_items_text": ", ".join(dec.missing_items), **dec.detail,
        "dba_check": dec.detail.get("business_name_match"), "months": rows, "file_notes": notes, "unreadable_files": unreadable,
        "ocr_available": OCR is not None, "elapsed_ms": int((time.time() - t0) * 1000), "peak_rss_mb": peak_rss_mb(),
        "version": VERSION, "is_test": test, "window_today": today.isoformat(), "ai_usage": (usage if debug or not usage else {k: v for k, v in usage.items() if k not in ("raw", "files")}),
    }


def review_result(application_id: str = "", test: bool = False, message: str = "Scanner error; saved for manual review.",
                  error: str = "scan_error", **extra) -> dict:
    """Every recovery path has the same valid, neutral result contract."""
    return {"application_id": application_id, "status": "REVIEW", "outcome": "REVIEW", "message": message,
            "next_screen": "review", "screen_message": "Thank you, we received your documents. A team member will review them and follow up.",
            "error": error, "avg_monthly_deposits": None, "negative_days_total": None, "negative_days_complete": False,
            "months_found": [], "months_missing": [], "months": [], "account_type": None,
            "version": VERSION, "is_test": test, **extra}
