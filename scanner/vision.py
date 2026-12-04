"""AI reader for the pages the text/OCR parse could not reconcile.

Sends one small group of pages at a time. A failed group is retried, then split, and a
group that already succeeded is kept. Page images are freed before the next group is built.
Off unless VISION_ENABLED=1 and an API key is set. The model only extracts facts.
"""
from __future__ import annotations
import base64
import datetime as dt
import gc
import io
import json
import os
import time
import urllib.request

import pymupdf

from .rules import MonthResult, name_match

MAX_PAGES_PER_FILE = 40
MODEL = lambda: os.environ.get("VISION_MODEL", "gpt-4.1-mini")
PRICE_IN, PRICE_OUT = 0.40, 1.60   # USD per 1M tokens, gpt-4.1-mini list price (override with VISION_PRICE_IN/OUT)

PROMPT = (
    "You read US bank statements (text and/or page images). The pages may hold ONE or SEVERAL monthly statements, "
    "and one statement may hold more than one account. "
    "Return ONLY JSON: {\"statements\":[{\"period_start\":\"YYYY-MM-DD\",\"period_end\":\"YYYY-MM-DD\","
    "\"bank\":\"bank name as printed\",\"account_names\":[\"every account holder / business / DBA name printed\"],"
    "\"account_type\":\"business|personal|unclear\",\"last4\":\"\","
    "\"beginning_balance\":number|null,\"ending_balance\":number|null,"
    "\"printed_total_deposits\":number|null,\"printed_total_withdrawals\":number|null,"
    "\"credit_amounts\":[number],\"debit_amounts\":[number],"
    "\"daily_ending_balances\":[{\"date\":\"YYYY-MM-DD\",\"balance\":number}],"
    "\"negative_balance_days\":integer|null,\"negative_basis\":\"printed_daily|running_balance|none_seen|unknown\"}]}. "
    "printed_total_deposits is the GROSS money-in the bank prints (Total Deposits / Deposits and other credits / "
    "Credits this period / Total Electronic Deposits). Do not subtract withdrawals, fees, or expenses from it. "
    "If the bank prints several credit subtotals, add only those printed credit totals. null if no total is printed. "
    "printed_total_withdrawals is money out as a positive number. "
    "credit_amounts = every individual deposit/credit/transfer-in, positive, copied exactly, none skipped, none invented, no totals. "
    "debit_amounts = every individual debit/withdrawal/check/fee, positive numbers. "
    "daily_ending_balances = every printed end-of-day balance you can see; empty if none are printed; do not invent days. "
    "Do not do any arithmetic yourself. account_type: 'business' if ANY business or trade name, LLC/Inc/Corp, DBA, or a product named Business/Commercial "
    "appears on the account; 'personal' only if only an individual's name and a personal/consumer product appear; otherwise 'unclear'. "
    "negative_balance_days = days whose ending balance was below zero, only if a daily or running balance is printed; "
    "if you cannot see every day, use null and unknown. Use null for anything not printed. One entry per statement period per account. No commentary."
)


def enabled() -> bool:
    return os.environ.get("VISION_ENABLED") == "1" and bool(os.environ.get("VISION_API_KEY") or os.environ.get("OPENAI_API_KEY"))


def _key() -> str:
    return os.environ.get("VISION_API_KEY") or os.environ["OPENAI_API_KEY"]


def _group_size() -> int:
    return max(1, int(os.environ.get("VISION_PAGE_GROUP", "4")))


def _retries() -> int:
    return max(0, int(os.environ.get("VISION_RETRIES", "2")))


def _max_calls() -> int:
    return max(1, int(os.environ.get("VISION_MAX_CALLS", "8")))


def _budget_s() -> float:
    return float(os.environ.get("VISION_BUDGET_S", "90"))


def _img_part(jpeg: bytes) -> dict:
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode(), "detail": "high"}}


def _page_jpeg(page) -> bytes:
    """One small grayscale JPEG. The pixmap is released before this returns."""
    rect = page.rect
    long_in = max(rect.width, rect.height) / 72 or 1
    dpi = 120 if long_in * 120 <= 1600 else max(72, int(1600 / long_in))
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
    try:
        from PIL import Image
        im = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        im.thumbnail((1600, 1600))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=60)
        im.close()
        return buf.getvalue()
    finally:
        pix = None


def _parts_for_range(doc, start: int, end: int) -> list[dict]:
    parts: list[dict] = []
    text_buf: list[str] = []
    for i in range(start, end):
        pg = doc[i]
        txt = pg.get_text("text", sort=True) or ""
        if len(txt.strip()) >= 60:
            text_buf.append(f"--- page {i + 1} ---\n{txt}")
        else:
            if text_buf:
                parts.append({"type": "text", "text": "\n".join(text_buf)})
                text_buf = []
            parts.append({"type": "text", "text": f"--- page {i + 1} (image) ---"})
            parts.append(_img_part(_page_jpeg(pg)))
        pg = None
    if text_buf:
        parts.append({"type": "text", "text": "\n".join(text_buf)})
    return parts


def _parts_for_image(name: str, data: bytes, notes: list[str]) -> list[dict]:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im = im.convert("RGB")
        im.thumbnail((1600, 1600))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=60)
        im.close()
        return [{"type": "text", "text": f"--- photo {name} ---"}, _img_part(buf.getvalue())]
    except Exception:
        notes.append(f"{name}: image could not be opened")
        return []


def _call(parts: list[dict]) -> tuple[dict, int, int]:
    body = json.dumps({
        "model": MODEL(), "temperature": 0, "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": parts}],
    }).encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions", data=body,
        headers={"Authorization": "Bearer " + _key(), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=int(os.environ.get("VISION_TIMEOUT_S", "45"))) as r:
        j = json.load(r)
    u = j.get("usage", {})
    return json.loads(j["choices"][0]["message"]["content"]), u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


def _is_timeout(err) -> bool:
    if isinstance(err, TimeoutError):
        return True
    blob = f"{type(err).__name__} {err}".lower()
    return "timeout" in blob or "timed out" in blob


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _to_months(data: dict, name_candidates: list[str], src: str) -> list[MonthResult]:
    from .extract import negative_days
    out = []
    for s in data.get("statements", []) or []:
        try:
            a = dt.date.fromisoformat(s["period_start"])
            b = dt.date.fromisoformat(s["period_end"])
        except Exception:
            continue
        if not 20 <= (b - a).days + 1 <= 35:
            continue
        mid = a + (b - a) / 2
        bb, eb = _num(s.get("beginning_balance")), _num(s.get("ending_balance"))
        pd_, pw = _num(s.get("printed_total_deposits")), _num(s.get("printed_total_withdrawals"))
        cr = [abs(x) for x in (s.get("credit_amounts") or []) if isinstance(x, (int, float)) and not isinstance(x, bool)]
        db = [abs(x) for x in (s.get("debit_amounts") or []) if isinstance(x, (int, float)) and not isinstance(x, bool)]
        sum_cr = round(sum(cr), 2) if cr else None
        wd = abs(pw) if pw is not None else (round(sum(db), 2) if db else None)
        notes = ["read by AI reader"]

        def ties(dv):
            return dv is not None and None not in (bb, eb, wd) and abs(bb + dv - abs(wd) - eb) <= max(5.0, 0.005 * abs(eb))

        reconciled = False
        if ties(pd_):
            dep, conf = pd_, 0.92
            reconciled = True
            if sum_cr is not None and abs(sum_cr - pd_) > 1:
                notes.append("printed total used; listed credits sum differs")
        elif ties(sum_cr):
            dep, conf = sum_cr, 0.92
            reconciled = True
            notes.append("deposits summed from listed credits (ties to balances)")
        else:
            net = round(sum_cr - wd, 2) if sum_cr is not None and wd is not None else None
            if pd_ is not None and sum_cr is not None and net is not None and abs(pd_ - net) <= 1 and abs(pd_ - sum_cr) > 1:
                dep, conf = sum_cr, 0.6
                notes.append("printed figure matched deposits minus withdrawals; gross deposits kept for review")
            else:
                dep = pd_ if pd_ is not None else sum_cr
                conf = 0.6 if dep is not None else 0.0
                if dep is not None:
                    notes.append("AI numbers do not tie to balances; needs a person")
            reconciled = False
        daily = {}
        for item in s.get("daily_ending_balances") or []:
            if not isinstance(item, dict):
                continue
            try:
                daily[dt.date.fromisoformat(str(item.get("date")))] = float(item["balance"])
            except (TypeError, ValueError, KeyError):
                continue
        # The model's own negative-day integer is not used. Only a daily series we can check counts.
        nd, complete = negative_days([], daily or None, bb, a, b, eb)
        names = " ; ".join(str(x) for x in (s.get("account_names") or []))
        out.append(MonthResult(
            month=f"{mid.year:04d}-{mid.month:02d}", gross_deposits=dep, deposit_count=None, negative_days=nd,
            negative_days_complete=bool(complete), confidence=conf,
            bank=str(s.get("bank") or ""), last4=str(s.get("last4") or "")[-4:],
            holder_text_match=name_match(name_candidates, names) if name_candidates else "no",
            account_type=s.get("account_type") if s.get("account_type") in ("business", "personal", "unclear") else "unclear",
            notes=notes, deposits_reconciled=reconciled and dep is not None,
        ))
    return out


def _attempt(parts, call, calls, deadline):
    last = None
    for _ in range(_retries() + 1):
        if calls[0] >= _max_calls() or time.time() > deadline:
            return None, "budget"
        calls[0] += 1
        try:
            return call(parts), None
        except Exception as e:
            last = e
    return None, last


def _read_span(doc, name, start, end, call, notes, acc, names, calls, deadline, depth):
    parts = _parts_for_range(doc, start, end)
    try:
        if not parts:
            return
        got, err = _attempt(parts, call, calls, deadline)
        if got:
            data, tin, tout = got
            acc["in"] += tin
            acc["out"] += tout
            acc["raw"].append({"file": name, "pages": [start + 1, end], "model_json": data})
            acc["months"] += _to_months(data, names, name)
            return
        if err == "budget":
            notes.append(f"{name} p{start + 1}-{end}: AI reader skipped (time or attempt budget)")
            return
        # Retry only this failed span, and only by splitting it. Successful spans stay in acc.
        if end - start > 1 and depth < 1 and calls[0] < _max_calls() and time.time() < deadline:
            mid = start + (end - start) // 2
            _read_span(doc, name, start, mid, call, notes, acc, names, calls, deadline, depth + 1)
            _read_span(doc, name, mid, end, call, notes, acc, names, calls, deadline, depth + 1)
            return
        why = "timed out" if _is_timeout(err) else f"failed ({type(err).__name__ if err else 'error'})"
        notes.append(f"{name} p{start + 1}-{end}: AI reader {why}")
    finally:
        parts.clear()
        gc.collect()


def _read_pdf(name, data, names, call, notes, calls, deadline):
    doc = pymupdf.open(stream=data, filetype="pdf")
    acc = {"months": [], "in": 0, "out": 0, "raw": []}
    try:
        if doc.needs_pass and not doc.authenticate(""):
            notes.append(f"{name}: password protected")
            return acc
        n = min(doc.page_count, MAX_PAGES_PER_FILE)
        if doc.page_count > MAX_PAGES_PER_FILE:
            notes.append(f"{name}: {doc.page_count} pages, only the first {MAX_PAGES_PER_FILE} were read")
        size = _group_size()
        for start in range(0, n, size):
            if calls[0] >= _max_calls() or time.time() > deadline:
                notes.append(f"{name}: AI reader skipped (time or attempt budget)")
                break
            _read_span(doc, name, start, min(n, start + size), call, notes, acc, names, calls, deadline, 0)
        return acc
    finally:
        doc.close()
        try:
            pymupdf.TOOLS.store_shrink(100)
        except Exception:
            pass
        gc.collect()


def read_files(files: list[tuple[str, bytes]], name_candidates: list[str], call=_call):
    """Returns (months, notes, usage dict). Page groups are sent one at a time."""
    notes: list[str] = []
    months: list[MonthResult] = []
    tin = tout = 0
    raw: list[dict] = []
    calls = [0]
    deadline = time.time() + _budget_s()
    for name, data in files[:20]:
        if calls[0] >= _max_calls() or time.time() > deadline:
            notes.append(f"{name}: AI reader skipped (time or attempt budget)")
            continue
        low = (name or "").lower()
        try:
            if data[:5] == b"%PDF-" or low.endswith(".pdf"):
                acc = _read_pdf(name, data, name_candidates, call, notes, calls, deadline)
                tin += acc["in"]
                tout += acc["out"]
                raw.extend(acc["raw"])
                got = acc["months"]
                months += got
                if not got and not any(name in n for n in notes):
                    notes.append(f"{name}: not read as a bank statement")
            elif low.endswith((".jpg", ".jpeg", ".png", ".webp")):
                parts = _parts_for_image(name, data, notes)
                if not parts:
                    continue
                try:
                    got, err = _attempt(parts, call, calls, deadline)
                finally:
                    parts.clear()
                if err or got is None:
                    why = "timed out" if _is_timeout(err) else f"failed ({type(err).__name__ if isinstance(err, Exception) else err})"
                    notes.append(f"{name}: AI reader {why}")
                    continue
                data_j, i, o = got
                tin += i
                tout += o
                raw.append({"file": name, "model_json": data_j})
                parsed = _to_months(data_j, name_candidates, name)
                months += parsed
                if not parsed:
                    notes.append(f"{name}: not read as a bank statement")
            else:
                notes.append(f"{name}: unsupported file type")
        except Exception as e:
            notes.append(f"{name}: could not be opened ({type(e).__name__})")
    pi = float(os.environ.get("VISION_PRICE_IN", PRICE_IN))
    po = float(os.environ.get("VISION_PRICE_OUT", PRICE_OUT))
    usage = {
        "model": MODEL(), "input_tokens": tin, "output_tokens": tout,
        "cost_usd": round(tin / 1e6 * pi + tout / 1e6 * po, 5), "raw": raw,
        "calls": calls[0],
    }
    return months, notes, usage
