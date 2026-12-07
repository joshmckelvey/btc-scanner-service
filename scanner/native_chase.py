"""Native INSTANCES/AMOUNT checking statements; no providers, OCR, or I/O.

Recognition is structural, not a bank, applicant, account, or date allowlist.
A recognized file is consumed even when invalid: None means unrelated ONLY.
Positioned amounts and posting dates, exhaustive pages, section counts/totals,
summary net and every printed EOD must agree before any daily coverage is strong.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict

from .bank_daily import token_cents
from .rules import MonthResult, name_match

NUMBER = r"(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}"
AMOUNT = rf"(?:-?\$?{NUMBER}|\(\$?{NUMBER}\)|\$?{NUMBER}-)"
MONEY = re.compile(rf"(?<!\S){AMOUNT}(?!\S)")
SHORT_DATE = r"\d{1,2}/\d{1,2}"
PAGE = re.compile(r"\bPage\s+(\d+)\s+of\s+(\d+)\b", re.I)
LONG_DATE = r"[A-Za-z]+\s+\d{1,2},\s+\d{4}"
PERIOD = re.compile(rf"({LONG_DATE})\s+through\s+({LONG_DATE})", re.I)
SUMMARY = re.compile(r"\bCHECKING\s+SUMMARY\b", re.I)
LABELS = {
    "deposits and additions": "deposits",
    "checks paid": "checks",
    "atm & debit card withdrawals": "atm",
    "electronic withdrawals": "electronic",
    "fees": "fees",
}
DAILY = "daily ending balance"


def _flat(value):
    return " ".join(value.split())


def _period(text):
    matches = PERIOD.findall(text)
    if len(matches) != 1:
        raise ValueError("missing/duplicate statement period")
    start, end = [dt.datetime.strptime(_flat(s), "%B %d, %Y").date() for s in matches[0]]
    if not 20 <= (end - start).days + 1 <= 35:
        raise ValueError("unsupported statement cycle length")
    return start, end


def _account(text):
    """Only the dated page-header account panel, never ledger/check images."""
    head = text.split("*start*", 1)[0]
    # Without native markers the first section still bounds the header.
    head = re.split(r"CHECKING\s+SUMMARY|DEPOSITS\s+AND\s+ADDITIONS|CHECKS\s+PAID|"
                    r"ATM\s+&\s+DEBIT\s+CARD|ELECTRONIC\s+WITHDRAWALS|DAILY\s+ENDING|CHECK\s+IMAGES", head, flags=re.I)[0]
    lines = head.splitlines()
    labels = [(i, m) for i, line in enumerate(lines)
              for m in re.finditer(r"\bAccount\s+Number\s*:", line, re.I)]
    if len(labels) != 1:
        raise ValueError("missing/duplicate header account identity")
    i, label = labels[0]
    candidates = []
    for j in range(max(0, i - 1), min(len(lines), i + 2)):
        segment = lines[j][label.end():] if j == i else lines[j][label.start():]
        if re.fullmatch(r"\s*[Xx*\d]{4,}\s*", segment):
            value = segment.strip()
            if len(re.sub(r"\D", "", value)) >= 4:
                candidates.append(value)
    if len(candidates) != 1:
        raise ValueError("missing/ambiguous actual header account")
    return candidates[0], label.start()


def _identity(first, panel):
    """Left mailing title adjacent to its address, not names in activity."""
    head = SUMMARY.split(first, maxsplit=1)[0]
    left = []
    for line in head.splitlines():
        if line.startswith("*start*") or line.startswith("*end*"):
            continue
        left.append(_flat(PERIOD.sub("", line)[:panel]))
    banks = [s for s in left if re.fullmatch(r"[A-Za-z][A-Za-z &.,'()-]*(?:Bank|Credit Union)[A-Za-z &.,'()-]*", s, re.I)]
    # Bank address, routing/envelope codes and the right customer-service panel
    # cannot be mistaken for the mailing addressee.
    titles = []
    for i, line in enumerate(left):
        if not re.match(r"^\d+[A-Za-z-]*\s+[A-Za-z]", line) or i == 0:
            continue
        title = left[i - 1]
        if not title or re.search(r"\d|\bbank\b|\bcredit union\b|\baccount\b|\bpage\b", title, re.I):
            continue
        if not re.search(r"[A-Za-z]", title):
            continue
        # The address must have a following locality/postal line. Multiple
        # apparent mailing titles are ambiguous, not a candidate-name search.
        locality = " ".join(left[i + 1:i + 3])
        if re.search(r"\b\d{5}(?:-\d{4})?\b", locality):
            titles.append(title)
    if len(banks) != 1 or len(titles) != 1:
        raise ValueError("missing/ambiguous institution or actual mailing holder")
    return banks[0], titles[0]


def _summary(first, data):
    hits = list(SUMMARY.finditer(first))
    if len(hits) != 1:
        raise ValueError("missing/duplicate checking summary")
    tail = first[hits[0].end():]
    lines = tail.splitlines()
    data["product"] = _flat(lines[0])
    if not data["product"]:
        raise ValueError("missing printed product")
    active, ended, values = False, False, {}
    data["summary"] = values
    closing_index = None
    for index, line in enumerate(lines[1:], 1):
        s = _flat(line)
        if not s:
            continue
        if re.fullmatch(r"INSTANCES\s+AMOUNT", s, re.I):
            if active:
                raise ValueError("duplicate summary column header")
            active = True
            continue
        if not active:
            raise ValueError("missing summary columns")
        boundary = re.fullmatch(rf"(Beginning|Ending) Balance\s+(?:(\d+)\s+)?({AMOUNT})", s, re.I)
        if boundary:
            key = "opening" if boundary[1].lower() == "beginning" else "closing"
            if key in data or (key == "opening" and boundary[2] is not None):
                raise ValueError("duplicate/malformed summary boundary")
            data[key] = token_cents(boundary[3])
            if key == "closing":
                if boundary[2] is None:
                    raise ValueError("missing overall printed item count")
                data["item_count"] = int(boundary[2])
                ended = True
                closing_index = index
                break
            continue
        row = re.fullmatch(rf"(.+?)\s+(\d+)\s+({AMOUNT})", s)
        if not row or row[1].lower() not in LABELS:
            raise ValueError("unknown/malformed summary category")
        key = LABELS[row[1].lower()]
        amount = token_cents(row[3])
        if key in values or (amount < 0 if key == "deposits" else amount > 0):
            raise ValueError("duplicate category or conflicting summary sign")
        values[key] = (int(row[2]), abs(amount))
    data["summary"] = values
    if not ended or "opening" not in data or "deposits" not in values:
        raise ValueError("incomplete checking summary")
    for line in lines[closing_index + 1:]:
        s = _flat(line)
        if not s:
            continue
        if s.startswith("*end*") or re.sub(r"\s+\(continued\)$", "", s, flags=re.I).lower() in LABELS:
            break
        if re.match(r"(?:Beginning|Ending)\s+Balance\b", s, re.I) or re.fullmatch(rf".+?\s+\d+\s+{AMOUNT}", s):
            raise ValueError("duplicate/additional summary boundary or category")
    if sum(n for n, _ in values.values()) != data["item_count"]:
        raise ValueError("summary category counts differ from overall count")
    net = sum(a if k == "deposits" else -a for k, (_, a) in values.items())
    if data["opening"] + net != data["closing"]:
        raise ValueError("summary opening/credits/debits/closing cent mismatch")


def _at_edge(pattern, line, edge):
    matches = [m for m in re.finditer(pattern, line) if abs(m.end() - edge) <= 3]
    if len(matches) != 1:
        raise ValueError("missing/duplicate/malformed positioned numeric column")
    return matches[0]


def _ledger(block, data):
    rows, totals, printed = defaultdict(list), defaultdict(list), {}
    issues = data["issues"]
    for page in block:
        section, anchors = None, None
        for line in (page.layout or page.text).splitlines():
            s = _flat(line)
            title = re.sub(r"\s+\(continued\)$", "", s, flags=re.I).lower()
            if title in LABELS or title == DAILY:
                section = LABELS.get(title, "daily")
                anchors = None
                continue
            if s.startswith(("*start*", "*end*")) or PAGE.fullmatch(s):
                continue
            if not section:
                continue
            if section == "daily":
                if re.fullmatch(r"(?:DATE\s+AMOUNT\s*)+", s, re.I):
                    anchors = True
                    continue
                pairs = list(re.finditer(rf"(?<!\S)({SHORT_DATE})\s+({AMOUNT})(?!\S)", line))
                if pairs:
                    if not anchors or re.sub(rf"(?<!\S)({SHORT_DATE})\s+({AMOUNT})(?!\S)", "", line).strip():
                        issues.append("malformed daily balance row")
                    for match in pairs:
                        try:
                            date = _posting_date(match[1], data)
                            if date in printed:
                                issues.append("duplicate printed daily date")
                            printed[date] = token_cents(match[2])
                        except ValueError as exc:
                            issues.append(str(exc))
                    continue
                if re.search(SHORT_DATE, s) or MONEY.search(line):
                    issues.append("unparsed daily date/amount")
                elif s and not re.fullmatch(r"\d{16,}", s):
                    section = None  # disclosures, never transaction evidence
                continue
            ah = re.search(r"\bAMOUNT\b", line)
            dh = re.search(r"\bPAID\b" if section == "checks" else r"\bDATE\b", line)
            if ah and dh:
                anchors = (dh.end(), ah.end())
                continue
            # CHECK NO./DESCRIPTION/PAID identifies the paid-date column, not
            # dates in descriptions. Duplicate check serials remain real rows.
            if s.lower().startswith("total "):
                expected = next(label for label, key in LABELS.items() if key == section)
                if not s.lower().startswith("total " + expected + " "):
                    issues.append("unexpected category subtotal")
                try:
                    if anchors is None:
                        raise ValueError("missing ledger column header")
                    amount = token_cents(_at_edge(rf"(?<!\S){AMOUNT}(?!\S)", line, anchors[1])[0])
                    if amount < 0:
                        raise ValueError("negative category subtotal")
                    totals[section].append(amount)
                except ValueError as exc:
                    issues.append(str(exc))
                section, anchors = None, None
                continue
            if not anchors:
                if re.search(SHORT_DATE, s) or MONEY.search(line):
                    issues.append("activity before column header")
                continue
            date_matches = [m for m in re.finditer(rf"(?<!\S){SHORT_DATE}(?!\S)", line)
                            if abs(m.end() - anchors[0]) <= 3]
            left_date = re.match(rf"^\s*({SHORT_DATE})(?![\d/])", line)
            candidate = (bool(re.match(r"^\s*\d+\s*[*^]", line)) if section == "checks"
                         else bool(left_date and left_date.start(1) < anchors[0]))
            # A numeric column without a posting date cannot disappear as a
            # wrapped description. Amounts elsewhere in descriptions are inert.
            column_money = [m for m in MONEY.finditer(line) if abs(m.end() - anchors[1]) <= 3]
            if not date_matches and not candidate:
                if column_money:
                    issues.append("undated positioned activity amount")
                continue
            try:
                if len(date_matches) != 1:
                    raise ValueError("missing/ambiguous positioned posting date")
                dm = date_matches[0]
                if section != "checks" and line[:dm.start()].strip():
                    raise ValueError("posting date not in left date column")
                if section == "checks" and not re.match(r"^\s*\d+\b", line):
                    raise ValueError("check row missing serial")
                date = _posting_date(dm[0], data)
                value = token_cents(_at_edge(rf"(?<!\S){AMOUNT}(?!\S)", line, anchors[1])[0])
                if value <= 0:
                    raise ValueError("nonpositive/unsupported section posting")
                rows[section].append((date, value))
            except ValueError as exc:
                issues.append(str(exc))
    summary = data.get("summary", {})
    for key in set(rows) | set(totals) | set(summary):
        count, amount = summary.get(key, (0, 0))
        actual = rows[key]
        if (len(actual), sum(a for _, a in actual)) != (count, amount):
            issues.append("section count/cent sum differs from summary: " + key)
        if totals[key] != ([amount] if count else []) and not (not count and totals[key] == [0]):
            issues.append("missing/duplicate/conflicting section subtotal: " + key)
    net = defaultdict(int)
    for key, activity in rows.items():
        for date, value in activity:
            net[date] += value if key == "deposits" else -value
    run, daily = data["opening"], {}
    for offset in range((data["end"] - data["start"]).days + 1):
        date = data["start"] + dt.timedelta(days=offset)
        run += net.get(date, 0)
        daily[date] = run
    if run != data["closing"]:
        issues.append("full ledger differs from printed closing to the cent")
    if not printed or any(daily.get(d) != amount for d, amount in printed.items()):
        issues.append("printed EOD differs from full ledger")
    if not set(net).issubset(printed):
        issues.append("ledger posting dates lack printed EOD corroboration")
    data.update(rows=rows, daily=daily, printed=printed)


def _posting_date(value, data):
    month, day = map(int, value.split("/"))
    candidates = []
    for year in {data["start"].year, data["end"].year}:
        try:
            date = dt.date(year, month, day)
        except ValueError:
            continue
        if data["start"] <= date <= data["end"]:
            candidates.append(date)
    if len(candidates) != 1:
        raise ValueError("invalid or outside-cycle posting/daily date")
    return candidates[0]


def read_account_summary_file(pages, names):
    """Parallel native-reader interface: unrelated None, otherwise MonthResults.

    The caller must NOT fall back to generic/provider parsing for a non-None
    result, including a malformed recognized file. Pass the entire file's pages.
    Negative-day policy is the actual inclusive printed cycle, not a rewritten
    calendar boundary; month label is the printed cycle's ending month.
    """
    if not pages:
        return None
    texts = [p.layout or p.text for p in pages]
    # A generic CHECKING SUMMARY is shared by other supported formats. Claim
    # only this counted-summary layout or its distinct positioned continuation.
    counted = any(SUMMARY.search(t) and re.search(r"\bINSTANCES\s+AMOUNT\b", t, re.I) for t in texts)
    continuation = any(re.search(r"\bAccount\s+Number\s*:", t, re.I) and PERIOD.search(t) and PAGE.search(t)
        and (re.search(r"CHECK\s+NO\..*?PAID.*?AMOUNT", t, re.I)
             or re.search(r"DATE\s+AMOUNT\s+DATE\s+AMOUNT", t, re.I)
             or ("*start*" in t and re.search(r"DEPOSITS\s+AND\s+ADDITIONS|CHECKS\s+PAID|DAILY\s+ENDING\s+BALANCE", t, re.I)))
        for t in texts)
    if not (counted or continuation):
        return None
    global_issues = []
    if [p.page for p in pages] != list(range(1, len(pages) + 1)):
        global_issues.append("incomplete/duplicate physical page sequence")
    if len({p.file for p in pages}) != 1:
        global_issues.append("multiple physical source files")
    blocks, current = [], []
    for page, text in zip(pages, texts):
        nums = PAGE.findall(text)
        if len(nums) == 1 and int(nums[0][0]) == 1 and current:
            blocks.append(current)
            current = []
        current.append(page)
    if current:
        blocks.append(current)
    records = []
    for block in blocks:
        first = block[0].layout or block[0].text
        data = {"issues": [], "bank": "", "holder": "", "account": "", "product": ""}
        # A damaged first header still belongs to its supplied cycle. Preserve
        # an unambiguous continuation period on the review row so the oldest
        # month waiver cannot silently discard malformed supplied evidence.
        periods = set()
        for page in block:
            try:
                periods.add(_period(page.layout or page.text))
            except ValueError:
                pass
        if len(periods) == 1:
            data["start"], data["end"] = next(iter(periods))
        try:
            data["start"], data["end"] = _period(first)
            data["account"], panel = _account(first)
            data["bank"], data["holder"] = _identity(first, panel)
            _summary(first, data)
            first_page = PAGE.findall(first)
            if len(first_page) != 1:
                raise ValueError("missing/duplicate printed page count")
            expected = int(first_page[0][1])
            if len(block) != expected:
                data["issues"].append("missing/extra statement pages")
            for index, page in enumerate(block, 1):
                text = page.layout or page.text
                if page.ocr or not page.layout:
                    data["issues"].append("native positioned page unavailable/OCR")
                if PAGE.findall(text) != [(str(index), str(expected))]:
                    data["issues"].append("page count/sequence mismatch")
                if _period(text) != (data["start"], data["end"]):
                    data["issues"].append("page statement-period mismatch")
                if _account(text)[0] != data["account"]:
                    data["issues"].append("continuation header account mismatch")
            _ledger(block, data)
        except (ValueError, KeyError, IndexError, ArithmeticError) as exc:
            data["issues"].append(str(exc) or "malformed recognized native statement")
        records.append(data)
    if any(d["issues"] for d in records):
        global_issues.append("supplied native file incomplete/conflicting; no fallback")
    out = []
    for data in records:
        issues = list(dict.fromkeys(data["issues"] + global_issues))
        complete = not issues
        end, start = data.get("end"), data.get("start")
        # Preserve a review sentinel even if all period headers are corrupted.
        month = end.strftime("%Y-%m") if end else ""
        summary = data.get("summary", {})
        deposits = summary.get("deposits")
        notes = []
        if complete:
            notes = ["native checking-summary all pages/account identity verified",
                     "summary and every section count/credit/debit/net reconcile to the cent",
                     f"verified {sum(len(v) for v in data['rows'].values())} ledger items; "
                     f"all {len(data['printed'])} printed EOD balances match; "
                     f"{len(data['daily'])} inclusive printed-cycle days reconstructed",
                     "nonposting dates carried only after full ledger proof; printed cycle boundaries retained"]
        notes += ["review conflict: native checking-summary " + issue for issue in issues]
        product = data.get("product", "")
        out.append(MonthResult(month=month, gross_deposits=deposits[1] / 100 if deposits else None,
            deposit_count=deposits[0] if deposits else None,
            negative_days=sum(v < 0 for v in data["daily"].values()) if complete else None,
            negative_days_complete=complete, confidence=.99 if complete else .75,
            bank=data["bank"], last4=re.sub(r"\D", "", data["account"])[-4:],
            holder_text_match=name_match(names, data["holder"]) if names else "no",
            account_type="business" if re.search(r"\b(?:business|commercial)\b", product, re.I) else "unclear",
            notes=notes, period_start=start.isoformat() if start else "", period_end=end.isoformat() if end else "",
            source_file=pages[0].file, financial_reconciled=complete, activity_verified=complete,
            beginning_balance=data["opening"] / 100 if "opening" in data else None,
            ending_balance=data["closing"] / 100 if "closing" in data else None))
    return out
