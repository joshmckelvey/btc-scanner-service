"""Read bank statements (PDF text layer, then OCR for scans) into per-month facts.

Months come from the dates printed on the statement, never from the file name.
Deposit totals are gross money-in. They are checked against the printed total and the
balance equation. Expenses are never subtracted from deposits.
"""
from __future__ import annotations
import calendar
import datetime as dt
import gc
import io
import re
from collections import Counter
from dataclasses import dataclass

import warnings
warnings.filterwarnings("ignore")
import pymupdf  # noqa: E402

from .rules import MonthResult, name_match  # noqa: E402

MAX_PAGES_PER_FILE = 80
MAX_PAGES_TOTAL = 240
# Long side of one OCR image, in pixels. A letter page at 200 dpi grayscale is about 4 MB.
# Pages are rendered one at a time; they are not kept.
OCR_LONG_PX = 2200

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
    # 1 July 2026 to 31 July 2026
    re.compile(rf"\b(\d{{1,2}})\s+({MON_RE})\.?\s+(\d{{4}})\s*(?:through|thru|to|-|–|—)\s*(\d{{1,2}})\s+({MON_RE})\.?\s+(\d{{4}})", re.I),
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
                    s = dt.date(int(g[2]), MONTHS[g[0].lower().rstrip(".")], int(g[1]))
                    e = dt.date(int(g[5]), MONTHS[g[3].lower().rstrip(".")], int(g[4]))
                elif pi == 1:
                    s = dt.date(_year(g[2]), int(g[0]), int(g[1]))
                    e = dt.date(_year(g[5]), int(g[3]), int(g[4]))
                elif pi == 2:
                    e = dt.date(int(g[4]), MONTHS[g[2].lower().rstrip(".")], int(g[3]))
                    sy = e.year if MONTHS[g[0].lower().rstrip(".")] <= e.month else e.year - 1
                    s = dt.date(sy, MONTHS[g[0].lower().rstrip(".")], int(g[1]))
                else:
                    s = dt.date(int(g[2]), MONTHS[g[1].lower().rstrip(".")], int(g[0]))
                    e = dt.date(int(g[5]), MONTHS[g[4].lower().rstrip(".")], int(g[3]))
            except (ValueError, KeyError):
                continue
            if 20 <= (e - s).days + 1 <= 35:
                out.append((s, e, m.start()))
    out.sort(key=lambda t: t[2])
    # the same period is repeated in the header of every page; keep the first of each
    seen = set()
    deduped = []
    for s, e, off in out:
        if (s, e) in seen:
            continue
        seen.add((s, e))
        deduped.append((s, e, off))
    return deduped


def money(tok: str) -> float:
    t = tok.strip()
    neg = t.startswith("-") or t.endswith("-") or ("(" in t and ")" in t)
    v = float(re.sub(r"[^0-9.]", "", t) or 0)
    return -v if neg else v


def _money_only(line: str):
    """A line that is nothing but one amount (the summary figure printed under its label)."""
    found = MONEY_RE.findall(line)
    if len(found) != 1:
        return None
    leftover = MONEY_RE.sub("", line)
    if re.fullmatch(r"[\s$]*", leftover):
        return money(found[0])
    return None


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


def _ocr_page(page, ocr_fn) -> str:
    """OCR a single page and drop the image before the next page is rendered."""
    rect = page.rect
    long_in = max(rect.width, rect.height) / 72 or 1
    dpi = 200 if long_in * 200 <= OCR_LONG_PX else max(96, int(OCR_LONG_PX / long_in))
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
    try:
        png = pix.tobytes("png")
    finally:
        pix = None
    try:
        return ocr_fn(png) or ""
    finally:
        del png


def _release_store():
    try:
        pymupdf.TOOLS.store_shrink(100)
    except Exception:
        pass
    gc.collect()


def read_pdf_pages(name: str, data: bytes, budget: list[int], ocr_fn=None) -> tuple[list[PageText], list[str]]:
    notes, pages = [], []
    doc = None
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return [], [f"{name}: not a readable PDF"]
    try:
        if doc.needs_pass:
            if not doc.authenticate(""):
                return [], [f"{name}: password protected"]
        n = min(doc.page_count, MAX_PAGES_PER_FILE)
        if doc.page_count > MAX_PAGES_PER_FILE:
            notes.append(f"{name}: only first {MAX_PAGES_PER_FILE} pages read")
        image_pages = 0
        for i in range(n):
            if budget[0] <= 0:
                notes.append("page budget reached")
                break
            budget[0] -= 1
            page = doc[i]
            txt = page.get_text("text", sort=True) or ""
            used_ocr = False
            if len(txt.strip()) < 60:
                image_pages += 1
                if ocr_fn is not None:
                    try:
                        txt = _ocr_page(page, ocr_fn) or ""
                        used_ocr = bool(txt.strip())
                    except Exception:
                        notes.append(f"{name} p{i+1}: OCR failed")
                        txt = ""
            if txt.strip():
                # raw text is not kept: it doubled the memory of every page and was only a fallback
                pages.append(PageText(name, i + 1, txt, used_ocr, ""))
            page = None
        if image_pages and ocr_fn is None:
            notes.append(f"{name}: no text layer (scan) and OCR is off")
    finally:
        if doc is not None:
            doc.close()
        _release_store()
    return pages, notes


def read_image(name: str, data: bytes, ocr_fn) -> tuple[list[PageText], list[str]]:
    if ocr_fn is None:
        return [], [f"{name}: image needs OCR and OCR is off"]
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.load()
        im.thumbnail((OCR_LONG_PX, OCR_LONG_PX))
        if im.mode not in ("L", "RGB"):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "PNG")
        png = buf.getvalue()
        im.close()
        txt = ocr_fn(png) or ""
        del png
    except Exception:
        return [], [f"{name}: OCR failed"]
    if not txt.strip():
        return [], [f"{name}: OCR produced no text"]
    return [PageText(name, 1, txt, True, "")], []


def _score_period(text: str, off: int) -> int:
    window = text[max(0, off - 120):off + 80].lower()
    score = 0
    if any(w in window for w in ("statement", "period", "through", "summary", "account")):
        score += 3
    if any(w in window for w in ("previous", "prior", "last statement")):
        score -= 6
    return score


def period_on_page(text: str):
    """The statement period printed on this page, ignoring a 'previous period' mention."""
    cands = find_periods(text)
    if not cands:
        return None
    cands.sort(key=lambda item: (_score_period(text, item[2]), -item[2]), reverse=True)
    return cands[0][0], cands[0][1]


def _date_hits(text: str) -> int:
    return len(re.findall(r"(?:^|\s)(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?(?:\s|$)", text))


def split_statements(pages: list[PageText]) -> list[Statement]:
    """One statement per period. A file can hold many months. The file name is not used.

    Pages with no period header join the open statement, unless their own transaction
    dates clearly belong to a different month (so a later month is not swallowed).
    """
    out: list[Statement] = []
    by_file: dict[str, list[PageText]] = {}
    for p in pages:
        by_file.setdefault(p.file, []).append(p)
    for fname, pgs in by_file.items():
        cur = None
        buf: list[str] = []
        ocr = False

        def flush():
            nonlocal cur, buf, ocr
            if cur is not None and buf:
                out.append(Statement(fname, cur[0], cur[1], "\n".join(buf), ocr, ""))
            cur, buf, ocr = None, [], False

        for p in pgs:
            per = period_on_page(p.text)
            if per:
                if cur is None or per != (cur[0], cur[1]):
                    flush()
                    cur = per
            elif cur is not None:
                inf = infer_period_from_dates(p.text)
                if inf and (inf[0].year, inf[0].month) != (cur[0].year, cur[0].month) and _date_hits(p.text) >= 3:
                    flush()
                    cur = inf
            if cur is None:
                inf = infer_period_from_dates(p.text)
                if inf and _date_hits(p.text) >= 2:
                    cur = inf
            if cur is not None:
                buf.append(p.text)
                ocr = ocr or p.ocr
        flush()
    return out


def infer_period_from_dates(text: str):
    """Month covered by the transaction dates printed in the text. Not the file name."""
    stamped = []
    for m, d, y in re.findall(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", text):
        try:
            mo, dy, yr = int(m), int(d), _year(y)
        except ValueError:
            continue
        if 1 <= mo <= 12 and 1 <= dy <= 31 and 1990 <= yr <= 2100:
            stamped.append((yr, mo))
    if stamped:
        yr, mo = Counter(stamped).most_common(1)[0][0]
        return dt.date(yr, mo, 1), dt.date(yr, mo, calendar.monthrange(yr, mo)[1])
    years = Counter(int(y) for y in re.findall(r"\b(20\d{2})\b", text) if 1990 <= int(y) <= 2100)
    if not years:
        return None
    year = years.most_common(1)[0][0]
    ms = Counter(int(m) for m, d in re.findall(r"(?:^|\s)(\d{1,2})[/-](\d{1,2})\b", text) if 1 <= int(m) <= 12 and 1 <= int(d) <= 31)
    if not ms:
        return None
    mo = ms.most_common(1)[0][0]
    return dt.date(year, mo, 1), dt.date(year, mo, calendar.monthrange(year, mo)[1])


DEP_LABELS = [
    r"total\s+electronic\s+deposits", r"total\s+electronic\s+credits", r"total\s+other\s+deposits",
    r"credits?(?:\(s\))?\s+this\s+period", r"deposits?\s+this\s+period",
    r"total\s+deposits\s+and\s+other\s+credits", r"deposits\s+and\s+other\s+credits", r"total\s+deposits\s+and\s+additions",
    r"deposits\s+and\s+additions", r"total\s+deposits\s+and\s+credits", r"deposits\s+and\s+credits",
    r"total\s+deposits\s*/\s*credits", r"deposits\s*/\s*credits", r"total\s+credits",
    r"total\s+deposits", r"total\s+additions", r"deposits\s+&\s+other\s+credits", r"electronic\s+credits\s+total",
]
WD_LABELS = [
    r"total\s+withdrawals\s+and\s+(?:other\s+)?debits", r"withdrawals\s+and\s+(?:other\s+)?debits",
    r"total\s+electronic\s+withdrawals", r"withdrawals?\s*/\s*debits",
    r"atm\s*&\s*debit.*?withdrawals", r"total\s+withdrawals", r"total\s+subtractions", r"total\s+debits",
    r"debits?(?:\(s\))?\s+this\s+period", r"electronic\s+withdrawals",
]
DEBIT_HDR = re.compile(r"\b(withdrawals?|debits?|checks paid|payments|subtractions|fees|service charges)\b", re.I)
CREDIT_HDR = re.compile(r"\b(deposits?|credits?|additions?)\b", re.I)
TXN_RE = re.compile(rf"^\s*(\d{{1,2}})[/-](\d{{1,2}})(?:[/-]\d{{2,4}})?\s+(.*?)\s+((?:{MONEY})(?:\s+(?:{MONEY}))?)\s*$")
_DATE_START = re.compile(r"^\d{1,2}[/-]\d{1,2}\b")
_HEADERISH = re.compile(r"^(total|subtotal|daily|deposits|withdrawals|ending|beginning|account|checking|transaction)\b", re.I)


def _logical_lines(text: str) -> list[str]:
    """Join a date line with the amount printed on the following line.

    Several banks (and the credit-union layout) put the description on the date line and
    the amount, sometimes with a running balance, on the next line.
    """
    raw = [ln.rstrip() for ln in text.splitlines()]
    out: list[str] = []
    i = 0
    while i < len(raw):
        s = raw[i].strip()
        if not s:
            i += 1
            continue
        if _DATE_START.match(s) and not MONEY_RE.search(s):
            desc: list[str] = []
            amounts: list[str] = []
            j = i + 1
            while j < len(raw) and j <= i + 4:
                nxt = raw[j].strip()
                if not nxt:
                    j += 1
                    continue
                if _DATE_START.match(nxt) or _HEADERISH.match(nxt):
                    break
                letters = re.sub(r"[^A-Za-z]", "", nxt)
                if MONEY_RE.search(nxt) and len(letters) <= 3 and len(nxt) <= 80:
                    amounts.append(nxt)
                    j += 1
                    if len(MONEY_RE.findall(" ".join(amounts))) >= 2:
                        break
                    continue
                if not amounts and len(nxt) <= 80:
                    desc.append(nxt)
                    j += 1
                    continue
                break
            if amounts:
                out.append(" ".join([s, *desc, *amounts]))
                i = j
                continue
        out.append(s)
        i += 1
    return out


def _labeled_amount(text: str, labels: list[str]) -> float | None:
    lines = text.splitlines()
    for pat in labels:
        rx = re.compile(pat, re.I)
        for i, ln in enumerate(lines):
            m = rx.search(ln)
            if not m:
                continue
            if re.search(r"daily|ledger", ln, re.I):
                continue
            # "net deposits" is deposits minus withdrawals. Never use it as the gross.
            if re.search(r"\b(net|less|minus)\b", ln, re.I):
                continue
            # a column header that names both money-in and money-out is not a total
            if re.search(r"deposit|credit|addition", ln, re.I) and re.search(r"withdraw|debit|subtraction", ln, re.I):
                continue
            toks = MONEY_RE.findall(ln[m.end():])
            if toks:
                return money(toks[0])
            if i + 1 < len(lines):
                v = _money_only(lines[i + 1])
                if v is not None:
                    return v
    return None


def summary_deposits(text: str) -> float | None:
    v = _labeled_amount(text, DEP_LABELS)
    if v is None or v < 0:
        return None
    return v


def summary_withdrawals(text: str) -> float | None:
    """Absolute money-out printed in the summary. Sign on the page is ignored."""
    v = _labeled_amount(text, WD_LABELS)
    if v is None:
        return None
    return abs(v)


def parse_summary_balances(text: str):
    on = r"(?:\s+on\s+(?:[A-Za-z]+\s+\d{1,2},?\s*\d{4}|\d{1,2}/\d{1,2}(?:/\d{2,4})?))?"
    b = re.search(r"beginning\s+balance" + on + r"[^\d\-\(\$]*(" + MONEY + ")", text, re.I)
    e = re.search(r"ending\s+balance" + on + r"[^\d\-\(\$]*(" + MONEY + ")", text, re.I)
    return (money(b.group(1)) if b else None, money(e.group(1)) if e else None)


def _ties(begin, dep, wd, end) -> bool:
    if None in (begin, dep, wd, end):
        return False
    return abs(begin + dep - abs(wd) - end) <= max(5.0, 0.005 * abs(end))


def parse_transactions(text: str, start: dt.date, end: dt.date, begin_bal):
    """Return list of (date, amount_signed, balance_after|None, section)."""
    txns = []
    section = None
    prev_bal = begin_bal
    for ln in _logical_lines(text):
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
        if hdr_only and len(s) < 90:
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
        if not toks:
            continue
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
        txns.append((d, amt, bal, section))
    return txns


def parse_daily_table(text: str, start: dt.date, end: dt.date):
    """Lines under 'Daily ending/ledger balance': pairs of date + amount, several per line is common."""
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


def _finalize_neg(count, complete, eod, days, end_bal):
    """An unverified count is unknown, not zero and not a partial tally."""
    if not complete or count is None:
        return None, False
    if end_bal is not None and days and eod.get(days[-1]) is not None:
        if abs(eod[days[-1]] - end_bal) > max(5.0, 0.005 * abs(end_bal)):
            return None, False
    return int(count), True


def negative_days(txns, daily, begin_bal, start: dt.date, end: dt.date, end_bal=None):
    """Count days whose end-of-day balance is below zero. Returns (count or None, complete)."""
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    eod: dict[dt.date, float] = {}
    if daily:
        bal = begin_bal
        for d in days:
            if d in daily:
                bal = daily[d]
            if bal is not None:
                eod[d] = bal
        complete = (begin_bal is not None or (days and days[0] in daily)) and len(eod) == len(days)
        return _finalize_neg(sum(1 for v in eod.values() if v < 0), complete, eod, days, end_bal)
    run = [t for t in txns if t[2] is not None]
    if run and len(run) == len(txns) and txns:
        last: dict[dt.date, float] = {}
        for d, _, bal, _s in txns:
            last[d] = bal
        bal = begin_bal
        for d in days:
            if d in last:
                bal = last[d]
            if bal is not None:
                eod[d] = bal
        complete = begin_bal is not None and len(eod) == len(days)
        return _finalize_neg(sum(1 for v in eod.values() if v < 0), complete, eod, days, end_bal)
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
            and days
            and days[-1] in eod
            and abs(eod[days[-1]] - end_bal) <= max(5.0, 0.005 * abs(end_bal))
        )
        return _finalize_neg(sum(1 for v in eod.values() if v < 0), tied, eod, days, end_bal)
    return None, False


PERSONAL_KW = re.compile(r"\b(personal|total checking|premier plus|everyday checking|advantage (?:safe|plus|relationship)|student checking|freedom checking|free checking|primary checking|simply checking)\b", re.I)
BUSINESS_KW = re.compile(r"\bbusiness\b|\bcommercial\b|\bllc\b|\binc\b\.?|\bcorp\b", re.I)
_BANK_RE = re.compile(
    r"\b(bank of america|wells fargo|capital one|jpmorgan|chase|citibank|citi|pnc|truist|regions|fifth third|usaa|fnbo|navy federal|credit union|national bank|bank)\b",
    re.I,
)


def account_type(text: str) -> str:
    head = text[:8000]
    if re.search(r"business\s+(complete|checking|advantage|fundamentals|basic|premium|banking|account|chec)|commercial (checking|account)|\bbusiness\b", head, re.I):
        return "business"
    if PERSONAL_KW.search(head):
        return "personal"
    return "unclear"


def bank_name(text: str) -> str:
    """The bank named in the header. 'Purchase' is not Chase; a transaction line is not the bank."""
    skip = re.compile(r"https?://|www\.|@|\.com(?:/|$)|customer service|^p\.?o\.? box|phone|1\.\d{3}", re.I)
    hits = []
    for i, ln in enumerate(text.splitlines()[:40]):
        s = ln.strip()
        s = re.sub(r"^(?:write us at|visit us at|mailed from)\s*:\s*", "", s, flags=re.I)
        if not (3 <= len(s) <= 80) or skip.search(s):
            continue
        if _DATE_START.match(s):
            continue
        if re.search(r"\b(purchase|payment|withdrawal|transfer|debit)\b", s, re.I):
            continue
        if _BANK_RE.search(s):
            hits.append((i, s))
    if not hits:
        return ""
    head = [h for h in hits if h[0] < 15] or hits
    head.sort(key=lambda h: (
        0 if re.search(r"bank of america|first national|wells fargo|credit union|chase|capital one", h[1], re.I) else 1,
        -len(h[1]),
    ))
    return head[0][1]


def last4(text: str) -> str:
    m = re.search(r"account\s*(?:number|no\.?|#|ending(?:\s+in)?)\s*[:#]?\s*([0-9xX*\- ]{4,})", text[:4000], re.I)
    if not m:
        return ""
    digits = re.sub(r"\D", "", m.group(1))
    return digits[-4:] if len(digits) >= 4 else ""


_ACCT_SPLIT = re.compile(r"account\s*(?:number|no\.?|#|ending(?:\s+in)?)\s*[:#]?\s*([0-9xX*\- ]{4,})", re.I)


def _acct_last4(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    return digits[-4:] if len(digits) >= 4 else ""


def account_segments(text: str) -> list[str]:
    """Split a combined statement into one piece per account number. Same number on every page stays one piece."""
    matches = [m for m in _ACCT_SPLIT.finditer(text) if _acct_last4(m.group(1))]
    last4s = [_acct_last4(m.group(1)) for m in matches]
    if len(set(last4s)) < 2:
        return [text]
    preamble = text[:matches[0].start()]
    segs: list[str] = []
    current = None
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[m.start():end]
        if last4s[i] != current:
            segs.append(preamble + "\n" + chunk)
            current = last4s[i]
        else:
            segs[-1] += chunk
    return segs or [text]


def analyze_statement(st: Statement, name_candidates: list[str]) -> MonthResult:
    text = st.text
    # the month that holds most of the statement, from the period dates, not the file name
    mid = st.start + (st.end - st.start) / 2
    ym = f"{mid.year:04d}-{mid.month:02d}"
    notes: list[str] = []
    conf = 0.0
    begin, end_b = parse_summary_balances(text)
    txns = parse_transactions(text, st.start, st.end, begin)
    printed = summary_deposits(text)
    printed_wd = summary_withdrawals(text)
    credits = [t for t in txns if t[1] > 0]
    debits = [t for t in txns if t[1] < 0]
    sum_credits = round(sum(t[1] for t in credits), 2) if credits else 0.0
    sum_debits = round(-sum(t[1] for t in debits), 2) if debits else 0.0
    wd_for_tie = printed_wd if printed_wd is not None else (sum_debits if debits else None)
    reconciled = False
    gross = None
    if printed is not None and _ties(begin, printed, wd_for_tie, end_b):
        gross = printed
        reconciled = True
        if credits and printed > 0 and abs(sum_credits - printed) / printed <= 0.03:
            conf = 0.97
        elif credits and printed > 0 and abs(sum_credits - printed) / printed > 0.03:
            conf = 0.9
            notes.append(f"printed total ${printed:,.2f} vs listed credits ${sum_credits:,.2f}")
        else:
            conf = 0.9
    elif printed is not None and credits and printed > 0 and abs(sum_credits - printed) / printed <= 0.03:
        gross = printed
        reconciled = True
        conf = 0.95
    elif credits and _ties(begin, sum_credits, sum_debits, end_b):
        gross = sum_credits
        reconciled = True
        conf = 0.9
        notes.append("deposits summed from transaction lines (ties to balances)")
        if printed is not None and abs(printed - (sum_credits - sum_debits)) <= max(1.0, 0.02 * sum_credits) and abs(printed - sum_credits) > 1:
            notes.append("printed figure matched deposits minus withdrawals; gross deposits used")
    elif printed is not None and credits and sum_credits and abs(printed - (sum_credits - sum_debits)) <= max(1.0, 0.02 * sum_credits) and abs(printed - sum_credits) > 1:
        # the printed "total" is net of expenses; gross is the credit sum, and it still needs a person
        gross = sum_credits
        reconciled = False
        conf = 0.65
        notes.append("printed figure matched deposits minus withdrawals; gross deposits kept but not fully reconciled")
    elif printed is not None:
        gross = printed
        reconciled = False
        conf = 0.65
        notes.append(f"printed total ${printed:,.2f} does not reconcile with the statement balances")
    elif credits:
        gross, conf = sum_credits, 0.55
        reconciled = False
        notes.append("deposits summed from transaction lines, no printed total")
    if st.ocr:
        notes.append("read by OCR")
        if not reconciled:
            conf = min(conf, 0.75)
    daily = parse_daily_table(text, st.start, st.end)
    nd, complete = negative_days(txns, daily, begin, st.start, st.end, end_b)
    return MonthResult(
        month=ym, gross_deposits=gross, deposit_count=len(credits) or None,
        negative_days=nd, negative_days_complete=bool(complete), confidence=round(conf, 2),
        bank=bank_name(text) or bank_name(st.raw), last4=last4(text),
        holder_text_match=name_match(name_candidates, text[:2500]) if name_candidates else "no",
        account_type=account_type(text[:3000]), notes=notes, deposits_reconciled=reconciled,
    )


def analyze_accounts(st: Statement, name_candidates: list[str]) -> list[MonthResult]:
    segs = account_segments(st.text)
    if len(segs) == 1:
        return [analyze_statement(st, name_candidates)]
    rows = []
    for seg in segs:
        rows.append(analyze_statement(Statement(st.file, st.start, st.end, seg, st.ocr, ""), name_candidates))
    return rows


def _better_row(new: MonthResult, old: MonthResult) -> bool:
    if bool(new.deposits_reconciled) != bool(old.deposits_reconciled):
        return bool(new.deposits_reconciled)
    if new.confidence != old.confidence:
        return new.confidence > old.confidence
    return (new.gross_deposits or 0) > (old.gross_deposits or 0)


def collapse_months(rows: list[MonthResult]) -> list[MonthResult]:
    """One row per month. Same account twice is not double-counted. A second account is not averaged in
    and its expenses are not subtracted. The business account, then the larger gross, is the one kept."""
    groups: dict[str, list[MonthResult]] = {}
    for r in rows:
        groups.setdefault(r.month, []).append(r)
    out = []
    for month in sorted(groups):
        acct: dict[str, MonthResult] = {}
        anon = 0
        for r in groups[month]:
            key = r.last4 or f"anon-{anon}"
            if not r.last4:
                anon += 1
            prev = acct.get(key)
            if prev is None or _better_row(r, prev):
                acct[key] = r
        chosen = list(acct.values())
        chosen.sort(key=lambda r: (
            1 if r.deposits_reconciled else 0,
            1 if r.account_type == "business" else 0,
            r.gross_deposits or 0,
            r.confidence,
        ), reverse=True)
        primary = chosen[0]
        if len(chosen) > 1:
            bits = []
            for o in chosen[1:]:
                dep = f"${o.gross_deposits:,.2f}" if o.gross_deposits is not None else "unread"
                bits.append(f"ending {o.last4 or '????'} {dep}")
            primary.notes = list(primary.notes) + [
                "multiple accounts on this statement; using this account's gross deposits only ("
                + "; ".join(bits) + " not added)"
            ]
        out.append(primary)
    return out


def _strong(rows: list[MonthResult]) -> bool:
    return bool(rows) and all(
        r.gross_deposits is not None and r.confidence >= 0.9 and r.deposits_reconciled for r in rows
    )


def scan_files(files: list[tuple[str, bytes]], name_candidates: list[str], ocr_fn=None):
    from . import vision
    # Text first, then local OCR for pages with no text layer. The AI reader is only asked
    # about files that still did not reconcile. It is not a reason to turn OCR off.
    budget = [MAX_PAGES_TOTAL]
    notes: list[str] = []
    unreadable = 0
    results: list[MonthResult] = []
    weak: list[tuple[str, bytes]] = []
    found_statement = False
    llm_text: list[str] = []
    from . import llm
    want_llm = llm.enabled()
    for name, data in files:
        low = (name or "").lower()
        if data[:5] == b"%PDF-" or low.endswith(".pdf"):
            pages, n = read_pdf_pages(name, data, budget, ocr_fn)
        elif low.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")):
            pages, n = read_image(name, data, ocr_fn)
        else:
            pages, n = [], [f"{name}: unsupported file type"]
        notes += n
        if not pages:
            unreadable += 1
            weak.append((name, data))
            continue
        sts = split_statements(pages)
        if sts:
            found_statement = True
        if want_llm:
            llm_text.append("\n".join(p.text for p in pages)[:20000])
        file_rows: list[MonthResult] = []
        for s in sts:
            file_rows.extend(analyze_accounts(s, name_candidates))
        file_rows = collapse_months(file_rows)
        results.extend(file_rows)
        if not _strong(file_rows):
            weak.append((name, data))
        del pages
        _release_store()
    if want_llm and (not results or any(r.confidence < 0.6 or r.gross_deposits is None or not r.deposits_reconciled for r in results)):
        try:
            alltext = "\n".join(llm_text)[:60000]
            lr = llm.extract(alltext, name_candidates)
            strong = {r.month for r in results if r.gross_deposits is not None and r.confidence >= 0.6 and r.deposits_reconciled}
            results += [r for r in lr if r.month not in strong]
            if lr:
                notes.append("LLM fallback used")
        except Exception:
            notes.append("LLM fallback failed")
    usage = None
    if vision.enabled() and weak:
        try:
            vm, vn, usage = vision.read_files(weak, name_candidates)
        except Exception:
            vm, vn, usage = [], ["AI reader failed"], None
        notes += vn
        strong_months = {r.month for r in results if r.gross_deposits is not None and r.confidence >= 0.9 and r.deposits_reconciled}
        added = 0
        for m in vm:
            if m.month in strong_months:
                continue
            results.append(m)
            added += 1
        if added:
            unreadable = 0
    results = collapse_months(results)
    del weak
    _release_store()
    return results, notes, unreadable, found_statement or bool(results), usage
