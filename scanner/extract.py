"""Read bank statements (PDF text layer, optional OCR) into per-month facts. No network, no LLM here."""
from __future__ import annotations
import calendar
import datetime as dt
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

import warnings
warnings.filterwarnings("ignore")
import pymupdf  # noqa: E402

from .rules import MonthResult, bank_identity, name_match, _readable  # noqa: E402
from .budget import check, ScanDeadline  # noqa: E402
from .printed_summary import texas_gulf_summary, wells_combined_summaries  # noqa: E402
from .bank_daily import gulf_daily  # noqa: E402
from .native_account_summary import read_account_summary_file  # noqa: E402
from .source_ledger import read_source_ledger_file  # noqa: E402
from .counted_source import read_counted_source_file  # noqa: E402
from .native_category_activity import read_category_activity_file  # noqa: E402
from .native_chase import read_account_summary_file as read_chase_file  # noqa: E402
from .native_cover_summary import read_cover_summary_file  # noqa: E402
from .native_counted_cycle import read_counted_cycle_file  # noqa: E402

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


def statement_header_date(text: str) -> dt.date | None:
    """A dated page header is evidence of the statement end, not a fee cycle."""
    m = re.search(rf"\b({MON_RE})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})\s+Page\s+\d+\s+of\s+\d+", text[:1500], re.I)
    if not m:
        return None
    try:
        return dt.date(int(m[3]), MONTHS[m[1].lower()], int(m[2]))
    except (ValueError, KeyError):
        return None


def activity_period(text: str) -> tuple[dt.date, dt.date, int] | None:
    """Wells Fargo prints MM/DD boundaries in its CURRENT activity summary."""
    h = re.search(r"Statement\s+period\s+activity\s+summary", text, re.I)
    if not h:
        return None
    seg = text[h.end():h.end() + 2500]
    b = re.search(r"Beginning\s+balance\s+on\s+(\d{1,2})/(\d{1,2})(?![\d/])", seg, re.I)
    e = re.search(r"Ending\s+balance\s+on\s+(\d{1,2})/(\d{1,2})(?![\d/])", seg, re.I)
    header = statement_header_date(text)
    if not (b and e and header) or (int(e[1]), int(e[2])) != (header.month, header.day):
        return None
    try:
        sy = header.year - ((int(b[1]), int(b[2])) > (header.month, header.day))
        start = dt.date(sy, int(b[1]), int(b[2]))
    except ValueError:
        return None
    if 20 <= (header - start).days + 1 <= 35:
        return start, header, h.start()
    return None


def find_periods(text: str) -> list[tuple[dt.date, dt.date, int]]:
    """Return (start, end, char_offset) for every statement-period header found."""
    printed = texas_gulf_summary(text)
    if printed and printed.get("start") and printed.get("end"):
        return [(printed["start"], printed["end"], 0)]
    current = activity_period(text)
    if current:
        return [current]
    # Category summaries state the PREVIOUS closing balance date, not day one.
    if re.search(r"\bCategory\s+Number\s+Amount\b", text, re.I):
        begin = re.search(r"Balance\s+Forward\s+From\s+(\d{1,2}/\d{1,2}/\d{2,4})", text, re.I)
        end = re.search(r"Ending\s+Balance\s+On\s+(\d{1,2}/\d{1,2}/\d{2,4})", text, re.I)
        if begin and end:
            try:
                def date(value):
                    m, d, y = value.split("/")
                    return dt.date(_year(y), int(m), int(d))
                start, finish = date(begin[1]) + dt.timedelta(days=1), date(end[1])
                if 20 <= (finish - start).days + 1 <= 35:
                    return [(start, finish, begin.start())]
            except ValueError:
                pass
    out = []
    for pi, pat in enumerate(PERIOD_PATTERNS):
        for m in pat.finditer(text):
            line_start = text.rfind("\n", 0, m.start()) + 1
            if re.search(r"fee\s+period|service\s+fee", text[line_start:m.start()], re.I):
                continue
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
    layout: str = ""


@dataclass
class Statement:
    file: str
    start: dt.date
    end: dt.date
    text: str
    ocr: bool = False
    raw: str = ""
    layout: str = ""
    printed_summary: dict | None = None
    printed_summary_ocr: bool | None = None
    native_layout: str = ""


def positioned_text(page) -> str:
    """Rebuild rows from word coordinates; right edges retain numeric column identity."""
    rows: list[list] = []
    for word in sorted(page.get_text("words"), key=lambda w: (w[1], w[0])):
        if not rows or abs(word[1] - rows[-1][0][1]) > 2:
            rows.append([word])
        else:
            rows[-1].append(word)
    lines = []
    for row in rows:
        line = ""
        for w in sorted(row, key=lambda w: w[0]):
            token = w[4]
            col = max(0, round(w[2] / 3) - len(token))
            if line:
                col = max(col, len(line) + 1)
            line += " " * max(0, col - len(line)) + token
        lines.append(line)
    return "\n".join(lines)


def read_pdf_pages(name: str, data: bytes, budget: list[int], ocr_fn=None) -> tuple[list[PageText], list[str]]:
    notes, pages = [], []
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return [], [f"{name}: not a readable PDF"]
    if doc.needs_pass:
        if not doc.authenticate(""):
            doc.close()
            return [], [f"{name}: password protected"]
    n = min(doc.page_count, MAX_PAGES_PER_FILE)
    if doc.page_count > MAX_PAGES_PER_FILE:
        notes.append(f"{name}: only first {MAX_PAGES_PER_FILE} pages read")
    for i in range(n):
        try:
            check()
        except ScanDeadline:
            notes.append(f"{name}: reader timeout (scan budget exhausted)")
            break
        if budget[0] <= 0:
            notes.append("page budget reached")
            break
        budget[0] -= 1
        page = doc[i]
        txt = page.get_text("text", sort=True)
        used_ocr = False
        if len(txt.strip()) < 60 and ocr_fn is not None:
            try:
                check()
                scale = min(200 / 72, 2200 / max(page.rect.width, page.rect.height, 1))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale))
                try:
                    txt = ocr_fn(pix.tobytes("png")) or ""
                finally:
                    del pix
                used_ocr = True
            except TimeoutError:
                notes.append(f"{name} p{i+1}: OCR reader timeout")
            except Exception:  # pragma: no cover
                notes.append(f"{name} p{i+1}: OCR failed")
        elif len(txt.strip()) < 60:
            notes.append(f"{name} p{i+1}: no text layer (scan) and OCR is off")
        pages.append(PageText(name, i + 1, txt, used_ocr,
                              page.get_text("text") if not used_ocr else "",
                              positioned_text(page) if not used_ocr else txt))
    doc.close()
    return pages, notes


def read_image(name: str, data: bytes, ocr_fn, budget=None) -> tuple[list[PageText], list[str]]:
    try:
        check()
    except ScanDeadline:
        return [], [f"{name}: reader timeout (scan budget exhausted)"]
    if budget is not None:
        if budget[0] <= 0:
            return [], ["page budget reached"]
        budget[0] -= 1
    if ocr_fn is None:
        return [], [f"{name}: image needs OCR and OCR is off"]
    try:
        check()
        txt = ocr_fn(data) or ""
    except TimeoutError:
        return [], [f"{name}: OCR reader timeout"]
    except Exception:
        return [], [f"{name}: OCR failed"]
    return [PageText(name, 1, txt, True, layout=txt)], []


def split_statements(pages: list[PageText]) -> list[Statement]:
    """One statement per period header. A file can hold many months. Pages without a header join the open one."""
    out: list[Statement] = []
    by_file: dict[str, list[PageText]] = {}
    for p in pages:
        by_file.setdefault(p.file, []).append(p)
    for fname, pgs in by_file.items():
        combined = wells_combined_summaries(pgs)
        if combined is not None:
            for record in combined:
                out.append(Statement(fname, record["start"], record["end"], record["text"],
                                     record["activity_ocr"], layout=record["layout"],
                                     printed_summary=record["summary"],
                                     printed_summary_ocr=record["summary_ocr"]))
            continue
        cur = None
        buf: list[str] = []
        raws: list[str] = []
        layouts: list[str] = []
        ocr = False
        for p in pgs:
            pers = find_periods(p.text)
            if pers:
                s, e, _ = pers[0]
                if cur is None or (s, e) != (cur[0], cur[1]):
                    if cur is not None:
                        out.append(Statement(fname, cur[0], cur[1], "\n".join(buf), ocr, "\n".join(raws), "\f".join(layouts)))
                        buf, raws, layouts, ocr = [], [], [], False
                    cur = (s, e)
            # Keep cover/header pages before the first activity summary (holder/product).
            buf.append(p.text); raws.append(p.raw); layouts.append(p.layout or p.text)
            ocr = ocr or p.ocr
        if cur is not None:
            out.append(Statement(fname, cur[0], cur[1], "\n".join(buf), ocr, "\n".join(raws), "\f".join(layouts)))
        elif pgs:
            # no period header at all: infer from transaction dates
            txt = "\n".join(p.text for p in pgs)
            inf = infer_period_from_dates(txt)
            if inf:
                out.append(Statement(fname, inf[0], inf[1], txt, any(p.ocr for p in pgs), "\n".join(p.raw for p in pgs), "\f".join(layouts)))
    for st in out:
        if st.printed_summary is not None:
            continue
        first_page = next((p for p in pages if p.file == st.file
                           and texas_gulf_summary(p.layout or p.text) is not None), None)
        if first_page is not None:
            summary = texas_gulf_summary(first_page.layout or first_page.text)
            if (summary.get("start"), summary.get("end")) == (st.start, st.end):
                st.printed_summary = summary
                st.printed_summary_ocr = first_page.ocr
                st.native_layout = "\f".join(p.layout or p.text for p in pages
                                            if p.file == st.file and not p.ocr)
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
    r"deposits\s*/\s*additions",
    r"total\s+deposits\s+and\s+credits", r"deposits\s+and\s+credits",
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
                if re.search(r"daily|ledger|your\s+total\s+deposits\s*=", ln, re.I):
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


def cents(value) -> int:
    return int(Decimal(str(value)).quantize(Decimal("0.01")) * 100)


def category_summary(text: str):
    """Parse only the printed Category/Number/Amount account summary table.

    Its non-overlapping credit components are flows; 'Your Total Deposits' in
    the account overview is a balance. Unknown/duplicate category rows cannot
    certify reconciliation. Input must retain positioned rows.
    """
    header = re.search(r"^\s*Category\s+Number\s+Amount\s*$", text, re.I | re.M)
    if not header:
        return None
    credit_labels = {"deposits", "automatic deposits", "miscellaneous credits"}
    debit_labels = {"debits", "automatic teller withdrawals", "automatic withdrawals", "card activity"}
    values, issues = {}, []
    begin = ending = None
    ended = False
    for line in text[header.end():].splitlines():
        if not line.strip():
            continue
        boundary = re.fullmatch(r"\s*(Balance\s+Forward\s+From|Ending\s+Balance\s+On)\s+"
                                r"\d{1,2}/\d{1,2}/\d{2,4}\s+(" + MONEY + r")\+?\s*", line, re.I)
        if boundary:
            if boundary[1].lower().startswith("balance"):
                if begin is not None:
                    issues.append("duplicate category beginning balance")
                begin = money(boundary[2])
            else:
                ending = money(boundary[2])
                ended = True
                break
            continue
        row = re.fullmatch(r"\s*([A-Za-z][A-Za-z ]*?)\s+(\d+)\s+(" + MONEY + r")\+?\s*", line)
        if not row:
            issues.append("unrecognized category summary row")
            continue
        label = " ".join(row[1].lower().split())
        amount = money(row[3])
        if label not in credit_labels | debit_labels or label in values or amount < 0:
            issues.append("unknown, duplicate or invalid category summary value")
            continue
        values[label] = amount
    credit = sum(cents(value) for label, value in values.items() if label in credit_labels)
    debit = sum(cents(value) for label, value in values.items() if label in debit_labels)
    reconciled = (ended and begin is not None and ending is not None and not issues
                  and bool(credit_labels & values.keys()) and bool(debit_labels & values.keys())
                  and cents(begin) + credit - debit == cents(ending))
    if not reconciled:
        issues.append("category summary credits/debits/net do not reconcile to the cent")
    return {"beginning": begin, "ending": ending, "deposits": credit / 100,
            "reconciled": bool(reconciled), "issues": list(dict.fromkeys(issues))}


def category_daily_balances(text: str, start: dt.date, end: dt.date, ending):
    """Sparse DAILY BALANCE SUMMARY dates remain unknown, never zero-filled."""
    header = re.search(r"DAILY\s+BALANCE\s+SUMMARY", text, re.I)
    if not header:
        return None, False
    pairs = {}
    conflict = False
    segment = text[header.end():]
    pattern = r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{2,4})\s+(" + MONEY + r")(?:[ \t]*([+-]))?"
    for match in re.finditer(pattern, segment):
        mo, day, year, amount, suffix = match.groups()
        amount = re.sub(r"\s+", "", amount) + (suffix or "")
        number = r"\$?(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}"
        if (not re.fullmatch(r"(?:-?" + number + r"|" + number + r"[-+]|\(" + number + r"\))", amount)
                or re.match(r"[ \t]*[-+().,]", segment[match.end():])):
            conflict = True
            continue
        try:
            date = dt.date(_year(year), int(mo), int(day))
        except ValueError:
            conflict = True
            continue
        if not start <= date <= end:
            conflict = True
            continue
        value = money(amount)
        if date in pairs and cents(pairs[date]) != cents(value):
            conflict = True
        pairs[date] = value
    if not pairs or conflict:
        return None, False
    complete = (len(pairs) == (end - start).days + 1 and ending is not None
                and end in pairs and cents(pairs[end]) == cents(ending))
    return sum(value < 0 for value in pairs.values()), complete


def _activity_value(text: str, label: str) -> float | None:
    h = re.search(r"Statement\s+period\s+activity\s+summary", text, re.I)
    if not h:
        return None
    seg = text[h.end():h.end() + 2500]
    seg = re.sub(r"-\s+(?=\$?\d)", "-", seg)
    m = re.search(label + r"[^\d\-\(\$]*(" + MONEY + ")", seg, re.I)
    return money(m[1]) if m else None


def parse_wells_transactions(text: str, start: dt.date, end: dt.date, begin, end_bal, printed):
    """Use printed column positions, never transfer descriptions, to sign activity.

    A balance is printed on the LAST transaction of a posting date. Every day's
    final balance and both printed totals must reconcile to the cent before the
    table can establish full negative-day coverage.
    """
    txns = []
    issues = []
    table_totals = []
    active = False
    anchors = None
    pending = None

    def finish():
        nonlocal pending
        if pending is None:
            return
        d, cr, db, bal = pending
        if (cr is None) == (db is None):
            issues.append("dated transaction missing an unambiguous amount column")
        else:
            amount = abs(cr) if cr is not None else -abs(db)
            txns.append((d, amount, bal, "credit" if cr is not None else "debit"))
        pending = None

    for line in text.splitlines():
        if re.search(r"^\s*Transaction\s+history", line, re.I):
            active = True
            anchors = None
            continue
        if not active:
            continue
        crh = re.search(r"\b(?:Additions|Credits)\b", line, re.I)
        dbh = re.search(r"\b(?:Subtractions|Debits)\b", line, re.I)
        blh = re.search(r"\bbalance\b", line, re.I)
        if crh and dbh and blh and crh.end() < dbh.end() < blh.end():
            anchors = (crh.end(), dbh.end(), blh.end())
            continue
        if re.match(r"^\s*(Totals?|Ending\s+balance)\b", line, re.I):
            finish()
            toks = MONEY_RE.findall(line)
            if re.match(r"^\s*Totals?\b", line, re.I) and len(toks) == 2:
                table_totals.append((abs(money(toks[0])), abs(money(toks[1]))))
            active = False
            continue
        if not anchors:
            continue
        dm = re.match(r"^\s*(\d{1,2})/(\d{1,2})(?![\d/])\s+", line)
        if dm:
            finish()
            mo, dy = int(dm[1]), int(dm[2])
            try:
                d = dt.date(end.year if mo == end.month else start.year, mo, dy)
            except ValueError:
                issues.append("invalid transaction date")
                continue
            if not start <= d <= end:
                issues.append("transaction date outside activity period")
                continue
            pending = [d, None, None, None]
        if pending is None:
            continue
        for m in MONEY_RE.finditer(line):
            distances = [abs(m.end() - a) for a in anchors]
            col = distances.index(min(distances))
            if distances[col] > 4:
                continue  # amount-like text in a description is not a numeric column
            if pending[col + 1] is not None:
                issues.append("duplicate amount in transaction column")
            pending[col + 1] = money(m[0])
    finish()
    wd = _activity_value(text, r"Withdrawals\s*/\s*(?:Subtractions|Debits)")
    wd = abs(wd) if wd is not None else None
    cr_total = sum(cents(t[1]) for t in txns if t[1] > 0)
    db_total = -sum(cents(t[1]) for t in txns if t[1] < 0)
    if any(a[0] > b[0] for a, b in zip(txns, txns[1:])):
        issues.append("transaction posting dates not chronological")
    reconciled = bool(txns) and not issues and None not in (begin, end_bal, printed, wd)
    if reconciled:
        reconciled = (cr_total == cents(printed) and db_total == cents(wd)
                      and cents(begin) + cr_total - db_total == cents(end_bal))
    if table_totals and any((cents(a), cents(b)) != (cr_total, db_total) for a, b in table_totals):
        reconciled = False
        issues.append("transaction-table totals differ")
    if len(table_totals) != 1:
        reconciled = False
        issues.append("missing or duplicate transaction-table totals")
    daily = {}
    run = cents(begin) if begin is not None else None
    for i, (d, amount, bal, _) in enumerate(txns):
        if run is not None:
            run += cents(amount)
        if bal is not None and (run is None or cents(bal) != run):
            reconciled = False
            issues.append("printed running balance does not reconcile")
        if i + 1 == len(txns) or txns[i + 1][0] != d:
            if bal is not None and run is not None and cents(bal) == run:
                daily[d] = bal
            else:
                issues.append("final transaction of a date has no verified EOD balance")
    if not reconciled:
        issues.append("Wells Fargo activity does not reconcile to printed credits/debits/net")
    complete = reconciled and not issues and begin is not None
    return txns, daily, reconciled, complete, list(dict.fromkeys(issues))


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
        # Column alignment spaces are not part of a heading's semantic length.
        # Keep the original positioned row intact for transaction parsing.
        if hdr_only and len(" ".join(s.split())) < 70:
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
            # Without a prior balance, a credit heading cannot erase a minus.
        else:
            if section == "debit":
                amt = -abs(amt)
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
        complete = complete and len(eod) == len(days)
        count = sum(1 for v in eod.values() if v < 0)
        return count if complete or count else None, complete
    run = [t for t in txns if t[2] is not None]
    if run and len(run) == len(txns):
        verified = begin_bal is not None and end_bal is not None
        previous = cents(begin_bal) if begin_bal is not None else None
        for _d, amount, balance, _s in txns:
            if previous is None or previous + cents(amount) != cents(balance):
                verified = False
            previous = cents(balance)
        verified = verified and previous == cents(end_bal)
        last: dict[dt.date, float] = {}
        for d, _, bal, _s in txns:
            last[d] = bal
        bal = begin_bal
        for d in days:
            if d in last:
                bal = last[d]
            if bal is not None:
                eod[d] = bal
        complete = verified and len(eod) == len(days)
        count = sum(1 for v in eod.values() if v < 0)
        return count if complete or count else None, complete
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
            and cents(eod[days[-1]]) == cents(end_bal)
        )
        count = sum(1 for v in eod.values() if v < 0)
        return count if tied or count else None, tied
    return None, False


PERSONAL_KW = re.compile(r"\b(personal|total checking|premier plus|everyday checking|advantage (?:safe|plus|relationship)|student checking|freedom checking|free checking|primary checking|simply checking)\b", re.I)
BUSINESS_KW = re.compile(r"\bbusiness\b|\bcommercial\b|\bllc\b|\binc\b\.?|\bcorp\b", re.I)


def account_header(text: str) -> str:
    """Keep title/holder/summary evidence, excluding counterparties and marketing."""
    stop = re.search(r"^\s*(?:Transaction\s+history|Deposits?\s+and\s+credits|Withdrawals?\s+and\s+debits|Deposit\s+Activity|Withdrawal\s+Activity|DEPOSITS\s*$|WITHDRAWALS\s*$|\d{1,2}[/-]\d{1,2}\b)", text, re.I | re.M)
    head = text[:stop.start()] if stop else text[:2500]
    # Wells Fargo can insert several pages of advertising before the summary.
    marketing = re.search(r"^\s*(?:You and Wells Fargo|Other Wells Fargo Benefits)\b", head, re.I | re.M)
    if marketing:
        summary = re.search(r"Statement\s+period\s+activity\s+summary", head, re.I)
        head = head[:marketing.start()] + (head[summary.start():] if summary else "")
    return head


def account_type(text: str) -> str:
    head = account_header(text)
    # A specific personal product title outranks a transfer to Business Checking.
    if re.search(r"^\s*Wells\s+Fargo\s+Everyday\s+Checking\b", head, re.I | re.M):
        return "personal"
    if re.search(r"business\s+(complete|checking|advantage|fundamentals|basic|premium|banking|account|chec)|commercial (checking|account)|\bbusiness\b", head, re.I):
        return "business"
    if PERSONAL_KW.search(head):
        return "personal"
    return "unclear"


def bank_name(text: str) -> str:
    if re.search(r"\bWells\s+Fargo\b", account_header(text), re.I):
        return "Wells Fargo"
    skip = re.compile(r"https?://|www\.|@|\.com(?:/|$)|customer service|^p\.?o\.? box|phone|1\.\d{3}", re.I)
    hits = []
    for ln in account_header(text).splitlines()[:80]:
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
    m = re.search(r"account\s*(?:number|no\.?|#|ending(?:\s+in)?)\s*[:#]?\s*([\dxX*][\dxX*\- ]*)", account_header(text), re.I)
    digits = re.sub(r"\D", "", m[1]) if m else ""
    return digits[-4:] if len(digits) >= 4 else ""


def analyze_statement(st: Statement, name_candidates: list[str]) -> MonthResult:
    text = st.text
    printed_summary = st.printed_summary or texas_gulf_summary(st.layout or text)
    if printed_summary is not None:
        return analyze_printed_summary(st, name_candidates, printed_summary)
    ym = f"{st.end.year:04d}-{st.end.month:02d}"
    # statements that start mid-month and end mid-next month: use the month holding most days
    mid = st.start + (st.end - st.start) / 2
    ym = f"{mid.year:04d}-{mid.month:02d}"
    notes: list[str] = []
    conf = 0.0
    begin, end_b = parse_summary_balances(text)
    txns = parse_transactions(st.layout or text, st.start, st.end, begin)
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
    financial_reconciled = None
    wells = bool(re.search(r"Wells\s+Fargo", text, re.I)
                 and re.search(r"Statement\s+period\s+activity\s+summary", text, re.I))
    if wells:
        layout = st.layout or text
        begin = _activity_value(layout, r"Beginning\s+balance\s+on\s+\d{1,2}/\d{1,2}")
        end_b = _activity_value(layout, r"Ending\s+balance\s+on\s+\d{1,2}/\d{1,2}")
        printed = _activity_value(layout, r"Deposits\s*/\s*Additions")
        txns, daily, financial_reconciled, complete, issues = parse_wells_transactions(
            layout, st.start, st.end, begin, end_b, printed)
        period = activity_period(text)
        if not period or period[:2] != (st.start, st.end):
            financial_reconciled, complete = False, False
            issues.append("current activity period not verified against statement header")
        credits = [t for t in txns if t[1] > 0]
        gross = printed
        conf = 0.99 if financial_reconciled and complete else (0.75 if printed is not None else 0.0)
        notes = issues
        if financial_reconciled:
            notes.append("printed credits/debits/net reconcile to the cent")
        if complete:
            nd, complete = negative_days([], daily, begin, st.start, st.end, end_b)
            notes.append("verified EOD balances carried over non-posting days")
        else:
            # Unverified or incomplete activity cannot prove any zero-negative days.
            nd, complete = None, False
    else:
        daily = parse_daily_table(text, st.start, st.end)
        nd, complete = negative_days(txns, daily, begin, st.start, st.end, end_b)
        summary = category_summary(st.layout or text)
        if summary is not None:
            gross = summary["deposits"]
            financial_reconciled = summary["reconciled"]
            conf = .99 if financial_reconciled else .75
            notes = summary["issues"]
            if financial_reconciled:
                notes.append("printed category credits/debits/net reconcile to the cent")
            nd, complete = category_daily_balances(st.layout or text, st.start, st.end, summary["ending"])
            complete = bool(complete and financial_reconciled)
            if not complete:
                notes.append("daily balances incomplete/unknown; negative-day coverage unverified")
    if st.ocr:
        conf = min(conf, 0.8)
        notes.append("read by OCR")
    header = account_header(text) + "\n" + account_header(st.raw)
    mr = MonthResult(
        month=ym, gross_deposits=gross, deposit_count=len(credits) or None,
        negative_days=nd, negative_days_complete=bool(complete), confidence=round(conf, 2),
        bank=bank_name(text) or bank_name(st.raw), last4=last4(text),
        holder_text_match=name_match(name_candidates, header) if name_candidates else "no",
        account_type=account_type(header), notes=notes,
    )
    for key, value in (("period_start", st.start.isoformat()), ("period_end", st.end.isoformat()),
                       ("source_file", st.file), ("financial_reconciled", financial_reconciled)):
        if key in MonthResult.__dataclass_fields__:
            setattr(mr, key, value)
    if (not st.ocr and financial_reconciled is True
            and "printed category credits/debits/net reconcile to the cent" in notes
            and isinstance(nd, int) and not isinstance(nd, bool) and nd >= 0):
        mr.negative_days_verified_minimum = nd
    return mr


def analyze_printed_summary(st: Statement, name_candidates: list[str], summary: dict) -> MonthResult:
    """A cent-exact financial proof is not a complete negative-day proof.

    Combined packs retain separate accounts; single-bank explicit cycles retain
    irregular boundaries. Do not carry sparse balances or choose repeated dates.
    """
    notes = list(summary["issues"])
    period_ok = (summary.get("start"), summary.get("end")) == (st.start, st.end)
    reconciled = bool(summary["reconciled"] and period_ok
                      and summary.get("bank") and summary.get("last4"))
    if not period_ok:
        notes.append("printed summary period differs from extracted statement period")
    if reconciled:
        notes.append("printed account summary credits/debits/net reconcile to the cent")
    nd, complete = None, False
    activity_verified = False
    summary_ocr = st.ocr if st.printed_summary_ocr is None else st.printed_summary_ocr
    if reconciled and not summary_ocr:
        if summary["kind"] == "Wells Fargo combined":
            txns, daily, activity_verified, complete, issues = parse_wells_transactions(
                st.layout, st.start, st.end, summary["beginning"], summary["ending"], summary["deposits"])
            complete = complete and not st.ocr
            activity_verified = activity_verified and not st.ocr
            notes.extend(issues)
            if complete:
                nd, complete = negative_days([], daily, summary["beginning"], st.start, st.end, summary["ending"])
                notes.append("complete bank activity/totals and every printed EOD reconcile; non-posting days retain verified ledger balance")
        elif summary["kind"] == "Texas Gulf Bank":
            proof = gulf_daily(st.native_layout or (st.layout if not st.ocr else "") or
                               (st.text if not st.ocr else ""), st.start, st.end, summary)
            nd, complete = proof["negative_days"], proof["complete"]
            activity_verified = complete
            notes.extend(proof["issues"])
            if complete:
                notes.append("complete bank activity counts/credits/debits/checks and daily corroboration reconcile to the cent; non-posting days retain verified ledger balance")
                if proof["repeated_dates"]:
                    notes.append("printed repeated daily dates independently resolved by exhaustive transaction ledger: " + ", ".join(proof["repeated_dates"]))
    if not complete:
        notes.append("daily balances incomplete/unknown; negative-day coverage unverified")
    if summary["kind"] == "Wells Fargo combined":
        notes.append("combined statement account retained separately; no account selection or transfer netting")
    if summary.get("primary"):
        notes.append("printed primary account designation; not an account-selection decision")
    summary_ocr = st.ocr if st.printed_summary_ocr is None else st.printed_summary_ocr
    if summary_ocr:
        notes.append("read by OCR")
    midpoint = st.start + (st.end - st.start) / 2
    return MonthResult(
        month=f"{midpoint.year:04d}-{midpoint.month:02d}",
        gross_deposits=summary.get("deposits"), deposit_count=summary.get("deposit_count"),
        negative_days=nd, negative_days_complete=complete,
        confidence=(.8 if summary_ocr else .99) if reconciled else .6,
        bank=summary.get("bank", ""), last4=summary.get("last4", ""),
        holder_text_match=name_match(name_candidates, account_header(st.text)) if name_candidates else "no",
        account_type="business", notes=notes, period_start=st.start.isoformat(),
        period_end=st.end.isoformat(), source_file=st.file, financial_reconciled=reconciled,
        printed_primary=summary.get("primary") is True,
        beginning_balance=summary.get("beginning"), ending_balance=summary.get("ending"),
        native_combined=summary["kind"] == "Wells Fargo combined",
        activity_verified=activity_verified,
    )


def _reader_strong(r: MonthResult) -> bool:
    return (r.gross_deposits is not None and r.negative_days_complete
            and getattr(r, "financial_reconciled", None) is not False
            and (r.confidence >= 0.9 or getattr(r, "financial_reconciled", None) is True))


def _record_rank(r: MonthResult):
    return (_reader_strong(r), getattr(r, "financial_reconciled", None) is True,
            r.negative_days_complete, bool(r.last4), r.confidence)


def _same_statement(a: MonthResult, b: MonthResult) -> bool:
    if a.month != b.month or (a.last4 and b.last4 and a.last4 != b.last4):
        return False
    a_key = getattr(a, "native_source_ledger_evidence", {}).get("account_key")
    b_key = getattr(b, "native_source_ledger_evidence", {}).get("account_key")
    if a_key and b_key and a_key != b_key:
        return False
    if a.bank and b.bank and bank_identity(a.bank) != bank_identity(b.bank):
        return False
    for key in ("period_start", "period_end"):
        av, bv = getattr(a, key, ""), getattr(b, key, "")
        if av and bv and av != bv:
            return False
    af, bf = getattr(a, "source_file", ""), getattr(b, "source_file", "")
    # Unknown account identifiers should not collapse separate account uploads.
    return bool(a.last4 and b.last4) or bool(af and af == bf)


def _facts_conflict(a: MonthResult, b: MonthResult) -> bool:
    if (a.gross_deposits is not None and b.gross_deposits is not None
            and cents(a.gross_deposits) != cents(b.gross_deposits)):
        return True
    if (a.negative_days_complete and b.negative_days_complete
            and a.negative_days != b.negative_days):
        return True
    return (a.account_type != "unclear" and b.account_type != "unclear"
            and a.account_type != b.account_type)


def _merge_record(results: list[MonthResult], incoming: MonthResult) -> None:
    for i, old in enumerate(results):
        # The category table explicitly dates its previous closing balance.
        # A failed AI read can mistake that for day one; prefer the verified
        # boundary only for the same source/account and exactly one prior day.
        for native, failed in ((old, incoming), (incoming, old)):
            try:
                previous_close = (dt.date.fromisoformat(native.period_start)
                                  - dt.timedelta(days=1)).isoformat()
            except ValueError:
                continue
            if (native.source_file and native.source_file == failed.source_file
                    and native.last4 and native.last4 == failed.last4
                    and native.bank and bank_identity(native.bank) == bank_identity(failed.bank)
                    and native.month == failed.month and native.period_end == failed.period_end
                    and failed.period_start == previous_close
                    and native.financial_reconciled is True and native.confidence >= .9
                    and "printed category credits/debits/net reconcile to the cent" in native.notes
                    and "read by AI reader" not in native.notes
                    and failed.financial_reconciled is False and "read by AI reader" in failed.notes):
                results[i] = native
                return
        if not _same_statement(old, incoming):
            continue
        # An explicitly failed secondary AI read is not independent financial
        # evidence against a cent-reconciled native read of the exact original.
        # Never apply this across files, accounts, periods, or two valid readers.
        for native, failed in ((old, incoming), (incoming, old)):
            exact_source = (bool(native.source_file) and native.source_file == failed.source_file
                            and bool(native.last4) and native.last4 == failed.last4
                            and bool(native.bank) and bank_identity(native.bank) == bank_identity(failed.bank)
                            and bool(native.period_start) and native.period_start == failed.period_start
                            and bool(native.period_end) and native.period_end == failed.period_end)
            if (exact_source and native.financial_reconciled is True and native.confidence >= .9
                    and "read by AI reader" not in native.notes
                    and failed.financial_reconciled is False and "read by AI reader" in failed.notes):
                note = "unreconciled secondary AI reading ignored; exact native source reconciles to the cent"
                if note not in native.notes:
                    native.notes.append(note)
                results[i] = native
                return
        conflict = _facts_conflict(old, incoming)
        # A complete, reconciled native record never loses to a weak fallback.
        winner, other = (incoming, old) if _record_rank(incoming) > _record_rank(old) else (old, incoming)
        if conflict:
            flag = ("review conflict: readers disagree for same statement "
                    f"({old.month}, account {old.last4 or incoming.last4 or 'unknown'}; "
                    f"deposits {old.gross_deposits} vs {incoming.gross_deposits}; "
                    f"negative days {old.negative_days} vs {incoming.negative_days})")
            if flag not in winner.notes:
                winner.notes.append(flag)
        for note in other.notes:
            if note.startswith("review conflict:") and note not in winner.notes:
                winner.notes.append(note)
        if getattr(other, "native_terminal_conflict", False):
            winner.native_terminal_conflict = True
            winner.native_periods_complete = False
        results[i] = winner
        return
    # Distinct accounts/periods remain separate, with an explicit review flag.
    for old in results:
        # A low-confidence/non-readable row cannot establish a second account.
        # Retain it diagnostically, but do not poison otherwise usable evidence.
        if old.month == incoming.month and _readable(old) and _readable(incoming):
            flag = "review conflict: multiple accounts or statement periods for one month"
            if flag not in old.notes:
                old.notes.append(flag)
            if flag not in incoming.notes:
                incoming.notes.append(flag)
    results.append(incoming)


def scan_files(files: list[tuple[str, bytes]], name_candidates: list[str], ocr_fn=None, progress=None):
    from . import llm, vision, verified_backup
    unique, seen = [], set()
    for name, data in files:
        digest = hashlib.sha256(data).digest()
        if digest not in seen:
            seen.add(digest)
            unique.append((name, data))
    files = unique
    # Local bounded OCR remains available even when the optional AI reader is on.
    budget = [MAX_PAGES_TOTAL]
    pages: list[PageText] = []
    notes: list[str] = []
    unreadable_files: set[str] = set()
    limited_files: set[str] = set()
    terminal_native_files: set[str] = set()
    results: list[MonthResult] = []
    source_results: dict[str, list[MonthResult]] = {}
    found_statement = False
    for index, (name, data) in enumerate(files):
        try:
            check()
        except ScanDeadline:
            notes.extend(f"{n}: reader timeout (scan budget exhausted)" for n, _ in files[index:])
            limited_files.update(n for n, _ in files[index:])
            break
        low = name.lower()
        if data[:5] == b"%PDF-" or low.endswith(".pdf"):
            p, n = read_pdf_pages(name, data, budget, ocr_fn)
        elif low.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")):
            p, n = read_image(name, data, ocr_fn, budget)
        else:
            p, n = [], [f"{name}: unsupported file type"]
        if not p and not any("timeout" in note for note in n):
            unreadable_files.add(name)
        if any("page budget" in note or "only first" in note or "timeout" in note for note in n):
            limited_files.add(name)
        pages += p
        notes += n
        native = read_account_summary_file(p, name_candidates)
        if native is None:
            native = read_source_ledger_file(p, name_candidates)
            if native is None:
                native = read_counted_source_file(p, name_candidates)
            if native is None:
                native = read_cover_summary_file(p, name_candidates)
            if native is None:
                native = read_category_activity_file(p, name_candidates)
            if native is None:
                native = read_chase_file(p, name_candidates)
            if native is None:
                native = read_counted_cycle_file(p, name_candidates)
        if native is not None:
            terminal_native_files.add(name)
            if not native:
                native = [MonthResult(month="", gross_deposits=None, source_file=name,
                    notes=["review conflict: recognized native file has no complete statement"])]
            complete = name not in limited_files and all(
                _reader_strong(row) and row.financial_reconciled is True and row.activity_verified
                and row.confidence >= .9 and row.source_file == name for row in native)
            for row in native:
                row.native_periods_complete = complete
                row.native_terminal_conflict = not complete
        sts = split_statements(p) if native is None else []
        found_statement = found_statement or bool(sts) or bool(native)
        # Analyze the bounded text just read now, so a later OCR/provider timeout
        # cannot throw away already-readable files. No additional pages or I/O.
        file_results = native if native is not None else [analyze_statement(st, name_candidates) for st in sts]
        for result in file_results:
            if name in limited_files:
                result.negative_days_complete = False
                if result.negative_days == 0:
                    result.negative_days = None
                result.notes.append("incomplete file read; needs review")
            source_results.setdefault(name, []).append(result)
            _merge_record(results, result)
        if progress is not None:
            progress(results, notes, len(unreadable_files), found_statement, None)

    def weak_files():
        weak = []
        for name, data in files:
            if name in limited_files or name in terminal_native_files:
                continue  # Never bypass resource limits or a terminal structural read.
            rows = source_results.get(name, [])
            if not rows or any(not _reader_strong(r) for r in rows):
                weak.append((name, data))
        return weak

    def tag_source(row, name):
        if "source_file" in MonthResult.__dataclass_fields__ and not row.source_file:
            row.source_file = name

    def failed_card_identity(row):
        # Exhaustively segmented, reconciled combined summaries establish the
        # actual account headers. An explicitly failed AI read of a printed
        # purchase card is not independent evidence of a third deposit account.
        # Never discard a valid reader, unknown source, period, bank, or account.
        name = row.source_file
        native = [r for r in source_results.get(name, [])
                  if "combined statement account retained separately; no account selection or transfer netting" in r.notes]
        if (not name or len(native) < 2 or not row.last4
                or row.financial_reconciled is not False or "read by AI reader" not in row.notes
                or not all(r.financial_reconciled is True and r.confidence >= .9 for r in native)
                or row.last4 in {r.last4 for r in native}
                or not any((bank_identity(row.bank), row.period_start, row.period_end)
                           == (bank_identity(r.bank), r.period_start, r.period_end) for r in native)):
            return False
        source = "\n".join(p.text for p in pages if p.file == name)
        if not re.search(r"\bCard\s+" + re.escape(row.last4) + r"\b", source, re.I):
            return False
        notes.append(f"{name}: failed secondary card-as-account reading ignored; printed account summaries identify deposit accounts")
        return True

    usage = None
    backup_on = verified_backup.enabled()
    if backup_on:
        duplicate_names = {name for name, count in Counter(name for name, _ in files).items() if count > 1}
        selected = [(name, data) for name, data in weak_files() if name not in duplicate_names]
        if duplicate_names:
            notes.append("Verified AI backup needs unique source filenames; ambiguous originals retained for human review")
        if selected:
            try:
                check()
                source_text = {name: {p.page: p.text for p in pages if p.file == name}
                               for name, _ in selected}
                recovered, backup_notes, usage = verified_backup.read_files(
                    selected, name_candidates, page_texts=source_text)
                notes += backup_notes
                selected_names = {name for name, _ in selected}
                by_source = {}
                rejected_sources = set()
                for row in recovered:
                    if (row.source_file in selected_names and _reader_strong(row)
                            and row.confidence >= .9 and row.financial_reconciled is True
                            and row.activity_verified is True
                            and "read by verified AI backup" in row.notes):
                        by_source.setdefault(row.source_file, []).append(row)
                    elif row.source_file in selected_names:
                        rejected_sources.add(row.source_file)
                for name in rejected_sources:
                    by_source.pop(name, None)
                for name, rows in by_source.items():
                    # Only independently verified complete-file evidence replaces
                    # a weak interpretation. Other files and terminal structural
                    # conflicts remain untouched, including real multi-accounts.
                    results[:] = [row for row in results if row.source_file != name]
                    source_results[name] = list(rows)
                    for row in rows:
                        _merge_record(results, row)
                    unreadable_files.discard(name)
                if progress is not None:
                    progress(results, notes, len(unreadable_files), found_statement or bool(results), usage)
            except TimeoutError:
                notes.append("Verified AI backup timeout; saved evidence needs human review")
            except Exception:
                notes.append("Verified AI backup reader failed; saved evidence needs human review")

    # One optional reader owns the remaining budget; never spend it on two
    # broad readers before the verified backup or retry an uncertain request.
    if not backup_on and llm.enabled():
        for name, _ in weak_files():
            try:
                check()
                alltext = "\n".join(p.text for p in pages if p.file == name)
                if not alltext.strip():
                    continue
                lr = llm.extract(alltext, name_candidates)
                for row in lr:
                    tag_source(row, name)
                    if failed_card_identity(row):
                        continue
                    _merge_record(results, row)
                    source_results.setdefault(name, []).append(row)
                if progress is not None:
                    progress(results, notes, len(unreadable_files), found_statement or bool(results), None)
                if lr:
                    unreadable_files.discard(name)
                    notes.append(f"{name}: LLM fallback used")
            except TimeoutError:
                notes.append(f"{name}: LLM reader timeout")
                break
            except Exception:
                notes.append(f"{name}: LLM fallback failed")
    if not backup_on and vision.enabled():
        selected = weak_files()
        if selected:
            try:
                check()
                vm, vn, usage = vision.read_files(selected, name_candidates)
                notes += vn
                for row in vm:
                    if len(selected) == 1:
                        tag_source(row, selected[0][0])
                    if failed_card_identity(row):
                        continue
                    _merge_record(results, row)
                    source = getattr(row, "source_file", "")
                    if source:
                        unreadable_files.discard(source)
            except TimeoutError:
                notes.append("AI reader timeout")
            except Exception:
                notes.append("AI reader fallback failed")
    for name, _ in files:
        if (name not in limited_files and not source_results.get(name)
                and not any(row.source_file == name for row in results)):
            unreadable_files.add(name)
    if limited_files:
        notes.append("Reader coverage incomplete: supplied pages exceeded reader limits or time budget")
    return results, notes, len(unreadable_files), found_statement or bool(results), usage
