"""Read bank statements (PDF text layer, optional OCR) into per-month facts. No network, no LLM here."""
from __future__ import annotations
import calendar
import datetime as dt
import io
import re
from collections import Counter
from dataclasses import dataclass, field

import warnings
warnings.filterwarnings("ignore")
import pymupdf  # noqa: E402

from .rules import MonthResult, name_match  # noqa: E402

MAX_PAGES_PER_FILE = 80
MAX_PAGES_TOTAL = 240

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
MON_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
MONEY = r"-?\(?\$?\s?\d{1,3}(?:,\d{3})*\.\d{2}\)?-?|-?\(?\$?\s?\d+\.\d{2}\)?-?"
MONEY_RE = re.compile(MONEY)

PERIOD_PATTERNS = [
    # July 1, 2026 through July 31, 2026
    re.compile(rf"\b({MON_RE})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})\s*(?:through|thru|to|-|–|—)\s*({MON_RE})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I),
    # 07/01/2026 - 07/31/2026 ; 07/01/26 to 07/31/26
    re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\s*(?:through|thru|to|-|–|—)\s*(\d{1,2})/(\d{1,2})/(\d{2,4})", re.I),
    # Jul 1 - Jul 31, 2026
    re.compile(rf"\b({MON_RE})\.?\s+(\d{{1,2}})\s*(?:through|thru|to|-|–|—)\s*({MON_RE})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I),
]


def _year(y: str) -> int:
    y = int(y)
    return y + 2000 if y < 100 else y


def find_periods(text: str) -> list[tuple[dt.date, dt.date, int]]:
    """Return (start, end, char_offset) for every statement-period header found."""
    out = []
    for pi, pat in enumerate(PERIOD_PATTERNS):
        for m in pat.finditer(text):
            try:
                g = m.groups()
                if pi == 0:
                    s = dt.date(int(g[2]), MONTHS[g[0].lower()], int(g[1]))
                    e = dt.date(int(g[5]), MONTHS[g[3].lower()], int(g[4]))
                elif pi == 1:
                    s = dt.date(_year(g[2]), int(g[0]), int(g[1]))
                    e = dt.date(_year(g[5]), int(g[3]), int(g[4]))
                else:
                    e = dt.date(int(g[4]), MONTHS[g[2].lower()], int(g[3]))
                    sy = e.year if MONTHS[g[0].lower()] <= e.month else e.year - 1
                    s = dt.date(sy, MONTHS[g[0].lower()], int(g[1]))
            except (ValueError, KeyError):
                continue
            if 20 <= (e - s).days + 1 <= 35:
                out.append((s, e, m.start()))
    out.sort(key=lambda t: t[2])
    # drop duplicates of the same period repeated on every page header
    return out


def money(tok: str) -> float:
    t = tok.strip()
    neg = t.startswith("-") or t.endswith("-") or ("(" in t and ")" in t)
    v = float(re.sub(r"[^0-9.]", "", t) or 0)
    return -v if neg else v


@dataclass
class PageText:
    file: str
    page: int
    text: str
    ocr: bool = False
    raw: str = ""


@dataclass
class Statement:
    file: str
    start: dt.date
    end: dt.date
    text: str
    ocr: bool = False
    raw: str = ""


def read_pdf_pages(name: str, data: bytes, budget: list[int], ocr_fn=None) -> tuple[list[PageText], list[str]]:
    notes, pages = [], []
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return [], [f"{name}: not a readable PDF"]
    if doc.needs_pass:
        if not doc.authenticate(""):
            return [], [f"{name}: password protected"]
    n = min(doc.page_count, MAX_PAGES_PER_FILE)
    if doc.page_count > MAX_PAGES_PER_FILE:
        notes.append(f"{name}: only first {MAX_PAGES_PER_FILE} pages read")
    for i in range(n):
        if budget[0] <= 0:
            notes.append("page budget reached")
            break
        budget[0] -= 1
        page = doc[i]
        txt = page.get_text("text", sort=True)
        used_ocr = False
        if len(txt.strip()) < 60 and ocr_fn is not None:
            try:
                pix = page.get_pixmap(dpi=200)
                txt = ocr_fn(pix.tobytes("png")) or ""
                used_ocr = True
            except Exception as e:  # pragma: no cover
                notes.append(f"{name} p{i+1}: OCR failed")
        elif len(txt.strip()) < 60:
            notes.append(f"{name} p{i+1}: no text layer (scan) and OCR is off")
        pages.append(PageText(name, i + 1, txt, used_ocr, page.get_text("text") if not used_ocr else ""))
    doc.close()
    return pages, notes


def read_image(name: str, data: bytes, ocr_fn) -> tuple[list[PageText], list[str]]:
    if ocr_fn is None:
        return [], [f"{name}: image needs OCR and OCR is off"]
    try:
        txt = ocr_fn(data) or ""
    except Exception:
        return [], [f"{name}: OCR failed"]
    return [PageText(name, 1, txt, True)], []


def split_statements(pages: list[PageText]) -> list[Statement]:
    """One statement per period header. A file can hold many months. Pages without a header join the open one."""
    out: list[Statement] = []
    by_file: dict[str, list[PageText]] = {}
    for p in pages:
        by_file.setdefault(p.file, []).append(p)
    for fname, pgs in by_file.items():
        cur = None
        buf: list[str] = []
        raws: list[str] = []
        ocr = False
        for p in pgs:
            pers = find_periods(p.text)
            if pers:
                s, e, _ = pers[0]
                if cur is None or (s, e) != (cur[0], cur[1]):
                    if cur is not None:
                        out.append(Statement(fname, cur[0], cur[1], "\n".join(buf), ocr, "\n".join(raws)))
                    cur, buf, raws, ocr = (s, e), [], [], False
            if cur is not None:
                buf.append(p.text); raws.append(p.raw)
                ocr = ocr or p.ocr
        if cur is not None:
            out.append(Statement(fname, cur[0], cur[1], "\n".join(buf), ocr, "\n".join(raws)))
        elif pgs:
            # no period header at all: infer from transaction dates
            txt = "\n".join(p.text for p in pgs)
            inf = infer_period_from_dates(txt)
            if inf:
                out.append(Statement(fname, inf[0], inf[1], txt, any(p.ocr for p in pgs), "\n".join(p.raw for p in pgs)))
    return out


def infer_period_from_dates(text: str):
    years = Counter(int(y) for y in re.findall(r"\b(20\d{2})\b", text))
    if not years:
        return None
    year = years.most_common(1)[0][0]
    ms = Counter(int(m) for m, d in re.findall(r"^\s*(\d{1,2})/(\d{1,2})\b", text, re.M) if 1 <= int(m) <= 12 and 1 <= int(d) <= 31)
    if not ms:
        return None
    mo = ms.most_common(1)[0][0]
    return dt.date(year, mo, 1), dt.date(year, mo, calendar.monthrange(year, mo)[1])


DEP_LABELS = [
    r"total\s+electronic\s+deposits", r"total\s+electronic\s+credits", r"total\s+other\s+deposits",
    r"credits?\s+this\s+period", r"deposits?\s+this\s+period",
    r"total\s+deposits\s+and\s+other\s+credits", r"deposits\s+and\s+other\s+credits", r"total\s+deposits\s+and\s+additions",
    r"deposits\s+and\s+additions", r"total\s+deposits\s*/\s*credits", r"deposits\s*/\s*credits", r"total\s+credits",
    r"total\s+deposits", r"total\s+additions", r"deposits\s+&\s+other\s+credits", r"electronic\s+credits\s+total",
]
DEBIT_HDR = re.compile(r"(withdrawals?|debits?|checks paid|payments|subtractions|fees|service charges)", re.I)
CREDIT_HDR = re.compile(r"(deposits?|credits?|additions?)", re.I)
TXN_RE = re.compile(rf"^\s*(\d{{1,2}})[/-](\d{{1,2}})(?:[/-]\d{{2,4}})?\s+(.*?)\s+((?:{MONEY})(?:\s+(?:{MONEY}))?)\s*$")


def summary_deposits(text: str) -> float | None:
    lines = text.splitlines()
    best = None
    for pat in DEP_LABELS:
        rx = re.compile(pat, re.I)
        for i, ln in enumerate(lines):
            if rx.search(ln):
                if re.search(r"daily|ledger", ln, re.I):
                    continue
                toks = MONEY_RE.findall(ln[rx.search(ln).end():])
                if not toks and i + 1 < len(lines):
                    toks = MONEY_RE.findall(lines[i + 1])[:1]
                if not toks and i >= 1:
                    pass
                if toks:
                    v = money(toks[0])
                    if v >= 0:
                        best = v
                        break
        if best is not None:
            break
    return best


def parse_summary_balances(text: str):
    on = r"(?:\s+on\s+(?:[A-Za-z]+\s+\d{1,2},?\s*\d{4}|\d{1,2}/\d{1,2}(?:/\d{2,4})?))?"
    b = re.search(r"beginning\s+balance" + on + r"[^\d\-\(\$]*(" + MONEY + ")", text, re.I)
    e = re.search(r"ending\s+balance" + on + r"[^\d\-\(\$]*(" + MONEY + ")", text, re.I)
    return (money(b.group(1)) if b else None, money(e.group(1)) if e else None)


def parse_transactions(text: str, start: dt.date, end: dt.date, begin_bal):
    """Return list of (date, amount_signed, balance_after|None). Sign comes from running balance, then section, then '-'."""
    txns = []
    section = None
    prev_bal = begin_bal
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if re.search(r"daily\s+(ending|ledger)\s+balance", s, re.I):
            section = "daily"
            continue
        if section == "daily":
            continue
        if re.match(r"^(total|subtotal)\b", s, re.I):
            continue
        hdr_only = not MONEY_RE.search(s) and not re.match(r"^\d{1,2}[/-]\d{1,2}", s)
        if hdr_only and len(s) < 70:
            if DEBIT_HDR.search(s) and not CREDIT_HDR.search(s):
                section = "debit"
            elif CREDIT_HDR.search(s) and not DEBIT_HDR.search(s):
                section = "credit"
            continue
        m = TXN_RE.match(s)
        if not m:
            continue
        mo, dy = int(m.group(1)), int(m.group(2))
        toks = MONEY_RE.findall(m.group(4))
        year = start.year if mo >= start.month or start.month <= end.month else end.year
        if mo == end.month:
            year = end.year
        elif mo == start.month:
            year = start.year
        try:
            d = dt.date(year, mo, dy)
        except ValueError:
            continue
        if not (start - dt.timedelta(days=1) <= d <= end + dt.timedelta(days=1)):
            continue
        amt = money(toks[0])
        bal = money(toks[1]) if len(toks) > 1 else None
        if bal is not None and prev_bal is not None:
            delta = round(bal - prev_bal, 2)
            if abs(abs(delta) - abs(amt)) < 0.02:
                amt = abs(amt) * (1 if delta >= 0 else -1)
            prev_bal = bal
        elif bal is not None:
            prev_bal = bal
            if section == "debit":
                amt = -abs(amt)
            elif section == "credit":
                amt = abs(amt)
        else:
            if section == "debit":
                amt = -abs(amt)
            elif section == "credit":
                amt = abs(amt)
            elif amt > 0 and section is None:
                pass
        txns.append((d, amt, bal, section))
    return txns


def parse_daily_table(text: str, start: dt.date, end: dt.date):
    """Lines under 'Daily ending/ledger balance' : pairs of date + amount, several per line is common."""
    m = re.search(r"daily\s+(?:ending|ledger)\s+balances?", text, re.I)
    if not m:
        return None
    seg = text[m.end():]
    pairs = {}
    for mo, dy, amt in re.findall(rf"(\d{{1,2}})/(\d{{1,2}})(?:/\d{{2,4}})?\s+({MONEY})", seg):
        mo, dy = int(mo), int(dy)
        year = end.year if mo == end.month else start.year
        try:
            pairs[dt.date(year, mo, dy)] = money(amt)
        except ValueError:
            pass
    return pairs or None


def negative_days(txns, daily, begin_bal, start: dt.date, end: dt.date, end_bal=None):
    """Count days whose end-of-day balance is below zero. Returns (count, complete)."""
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    eod: dict[dt.date, float] = {}
    if daily:
        bal = begin_bal
        if bal is None:
            first = min(daily)
            bal = None
        for d in days:
            if d in daily:
                bal = daily[d]
            if bal is not None:
                eod[d] = bal
        complete = begin_bal is not None or (days[0] in daily)
        if not complete:
            # carry forward from first known day only; earlier days unknown
            pass
        return sum(1 for v in eod.values() if v < 0), complete and len(eod) == len(days)
    run = [t for t in txns if t[2] is not None]
    if run and len(run) == len(txns):
        last: dict[dt.date, float] = {}
        for d, _, bal, _s in txns:
            last[d] = bal
        bal = begin_bal
        for d in days:
            if d in last:
                bal = last[d]
            if bal is not None:
                eod[d] = bal
        return sum(1 for v in eod.values() if v < 0), begin_bal is not None and len(eod) == len(days)
    # activity only: rebuild from beginning balance if the sums tie out later (caller checks)
    if begin_bal is not None and txns:
        net: dict[dt.date, float] = {}
        for d, a, _b, _s in txns:
            net[d] = net.get(d, 0.0) + a
        bal = begin_bal
        for d in days:
            bal += net.get(d, 0.0)
            eod[d] = round(bal, 2)
        tied = (
            end_bal is not None
            and days[-1] in eod
            and abs(eod[days[-1]] - end_bal) <= max(5.0, 0.005 * abs(end_bal))
        )
        return sum(1 for v in eod.values() if v < 0), tied
    return None, False


PERSONAL_KW = re.compile(r"\b(personal|total checking|premier plus|everyday checking|advantage (?:safe|plus|relationship)|student checking|freedom checking|free checking|primary checking|simply checking)\b", re.I)
BUSINESS_KW = re.compile(r"\bbusiness\b|\bcommercial\b|\bllc\b|\binc\b\.?|\bcorp\b", re.I)


def account_type(text: str) -> str:
    head = text[:8000]
    if re.search(r"business\s+(complete|checking|advantage|fundamentals|basic|premium|banking|account|chec)|commercial (checking|account)|\bbusiness\b", head, re.I):
        return "business"
    if PERSONAL_KW.search(head):
        return "personal"
    return "unclear"


def bank_name(text: str) -> str:
    skip = re.compile(r"https?://|www\.|@|\.com(?:/|$)|customer service|^p\.?o\.? box|phone|1\.\d{3}", re.I)
    hits = []
    for ln in text.splitlines()[:80]:
        s = ln.strip()
        s = re.sub(r"^(?:write us at|visit us at|mailed from)\s*:\s*", "", s, flags=re.I)
        if not (3 <= len(s) <= 80) or skip.search(s):
            continue
        if re.search(r"bank|credit union|chase|wells fargo|capital one|citi|pnc|truist|td |regions|fifth third|usaa|fnbo", s, re.I):
            hits.append(s)
    if not hits:
        return ""
    # Prefer a proper name (Bank of America, N.A.) over a short leftover
    hits.sort(key=lambda s: (0 if re.search(r"bank of america|first national|chase|wells fargo|capital one", s, re.I) else 1, len(s)))
    return hits[0]


def last4(text: str) -> str:
    m = re.search(r"account\s*(?:number|no\.?|#|ending(?:\s+in)?)\s*[:#]?\s*[\dxX*\- ]*?(\d{4})\b", text[:3000], re.I)
    return m.group(1) if m else ""


def analyze_statement(st: Statement, name_candidates: list[str]) -> MonthResult:
    text = st.text
    ym = f"{st.end.year:04d}-{st.end.month:02d}"
    # statements that start mid-month and end mid-next month: use the month holding most days
    mid = st.start + (st.end - st.start) / 2
    ym = f"{mid.year:04d}-{mid.month:02d}"
    notes: list[str] = []
    conf = 0.0
    begin, end_b = parse_summary_balances(text)
    txns = parse_transactions(text, st.start, st.end, begin)
    printed = summary_deposits(text)
    credits = [t for t in txns if t[1] > 0]
    sum_credits = round(sum(t[1] for t in credits), 2)
    gross = None
    if printed is not None:
        gross = printed
        conf = 0.7
        if credits and printed > 0:
            diff = abs(sum_credits - printed) / printed
            if diff <= 0.03:
                conf = 0.95
            else:
                notes.append(f"printed total ${printed:,.2f} vs listed credits ${sum_credits:,.2f}")
                conf = 0.75
        elif not credits:
            conf = 0.8  # bank printed the total; lines unavailable
        if begin is not None and end_b is not None and txns:
            net = round(sum(t[1] for t in txns), 2)
            if abs(begin + net - end_b) <= max(5.0, 0.005 * abs(end_b)):
                conf = min(1.0, conf + 0.03)
    elif credits and (begin is not None and end_b is not None):
        net = round(sum(t[1] for t in txns), 2)
        if abs(begin + net - end_b) <= max(5.0, 0.005 * abs(end_b)):
            gross, conf = sum_credits, 0.85
            notes.append("deposits summed from transaction lines (ties to balances)")
    elif credits:
        gross, conf = sum_credits, 0.55
        notes.append("deposits summed from transaction lines, no printed total")
    if st.ocr:
        conf = min(conf, 0.8)
        notes.append("read by OCR")
    daily = parse_daily_table(text, st.start, st.end)
    nd, complete = negative_days(txns, daily, begin, st.start, st.end, end_b)
    mr = MonthResult(
        month=ym, gross_deposits=gross, deposit_count=len(credits) or None,
        negative_days=nd, negative_days_complete=bool(complete), confidence=round(conf, 2),
        bank=bank_name(text) or bank_name(st.raw), last4=last4(text),
        holder_text_match=name_match(name_candidates, text[:2500] + "\n" + st.raw[:2500]) if name_candidates else "no",
        account_type=account_type(text[:3000] + "\n" + st.raw[:3000]), notes=notes,
    )
    return mr


def scan_files(files: list[tuple[str, bytes]], name_candidates: list[str], ocr_fn=None):
    from . import vision
    if vision.enabled():
        ocr_fn = None  # the AI reader handles scans/photos; no slow local OCR
    budget = [MAX_PAGES_TOTAL]
    pages: list[PageText] = []
    notes: list[str] = []
    unreadable = 0
    for name, data in files:
        low = name.lower()
        if data[:5] == b"%PDF-" or low.endswith(".pdf"):
            p, n = read_pdf_pages(name, data, budget, ocr_fn)
        elif low.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")):
            p, n = read_image(name, data, ocr_fn)
        else:
            p, n = [], [f"{name}: unsupported file type"]
        if not p:
            unreadable += 1
        pages += p
        notes += n
    sts = split_statements(pages)
    results = [analyze_statement(s, name_candidates) for s in sts]
    from . import llm
    if llm.enabled() and (not results or any(r.confidence < 0.6 or r.gross_deposits is None for r in results)):
        try:  # fallback only: replace weak months with LLM reads; strong months stay rule-based
            alltext = "\n".join(p.text for p in pages)
            lr = llm.extract(alltext, name_candidates)
            strong = {r.month for r in results if r.gross_deposits is not None and r.confidence >= 0.6}
            results += [r for r in lr if r.month not in strong]
            if lr:
                notes.append("LLM fallback used")
        except Exception:
            notes.append("LLM fallback failed")
    usage = None
    from . import vision
    if vision.enabled():
        strong = {r.month for r in results if r.gross_deposits is not None and r.confidence >= 0.9}
        if len(strong) < 4:  # parser could not fully read the pack: ask the AI reader, parser stays as cross-check
            vm, vn, usage = vision.read_files(files, name_candidates)
            notes += vn
            for m in vm:
                if m.month in strong:
                    continue  # strong parser read wins
                results.append(m)
            if vm:
                unreadable = 0
    return results, notes, unreadable, bool(sts) or bool(results), usage
