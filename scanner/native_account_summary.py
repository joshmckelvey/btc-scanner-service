"""Native Statement Ending / Account Summary format; no OCR, providers or I/O.

Recognition is structural, not applicant/account/month specific. A recognized file
is handled exhaustively (including image enclosures), never cherry-picked. Money
is integer cents; sparse daily tables are checks on complete ledgers, not zeroes.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from collections import Counter, defaultdict
from decimal import Decimal

from .rules import MonthResult, name_match

DATE = r"\d{2}/\d{2}/\d{4}"
NUMBER = r"(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}"
AMOUNT = rf"(?<!\S)(?:-?\${NUMBER}|\(\${NUMBER}\)|\${NUMBER}-)(?!\S)"
PAIR = re.compile(rf"({DATE})\s+({AMOUNT})")
HEADER = re.compile(rf"Statement\s+Ending\s+({DATE})", re.I)
PAGE = re.compile(r"\bPage\s+(\d+)\s+of\s+(\d+)\b", re.I)
SECTIONS = {"Deposits", "Electronic Credits", "Electronic Debits", "Checks Cleared", "Account Activity", "Daily Balances"}


def _date(s):
    return dt.datetime.strptime(s, "%m/%d/%Y").date()


def _cents(s):
    sign = -1 if s.startswith(("-", "(")) or s.endswith("-") else 1
    return sign * int(Decimal(re.sub(r"[^\d.]", "", s)) * 100)


def _flat(s):
    return " ".join(s.split())


def _bank(head):
    # Institution identifiers, not applicant allowlists. Logos in this template
    # may be raster-only: use the explicit Online Access identity, never adverts.
    m = re.search(r"Online\s+Access\s+(?:https?://)?(?:www\.)?([a-z0-9.-]+)", head, re.I)
    domains = {"txnationalbank.com": "Texas National Bank", "citizensbanktx.com": "Citizens Bank"}
    if m:
        return domains.get(m[1].lower(), m[1].lower())
    for line in head.splitlines():
        s = _flat(line)
        if re.fullmatch(r"[A-Za-z][A-Za-z &.'-]*(?:Bank|Credit Union)", s):
            return s
    return ""


def _summary(block):
    first = block[0].layout or block[0].text
    h = HEADER.search(first)
    end = _date(h[1])
    data = {"end": end, "month": end.strftime("%Y-%m"), "issues": [], "tx": [], "daily": {}}
    issues = data["issues"]
    try:
        table = re.split(r"Account\s+Summary", first, flags=re.I)[1]
        table = re.split(r"^\s*(?:Account\s+Activity|Deposits|Electronic\s+Credits)\s*$", table, flags=re.M | re.I)[0]
        summary_lines = [_flat(line) for line in table.splitlines() if line.strip()]
        if len(summary_lines) != 5 or summary_lines[0] != "Date Description Amount":
            issues.append("unknown or additional account summary rows")
        # Summary must contain exactly the four printed accounting facts.
        patterns = {
            "begin": rf"^\s*({DATE})\s+Beginning\s+Balance\s+({AMOUNT})\s*$",
            "credits": rf"^\s*(\d+)\s+Credit\(s\)\s+This\s+Period\s+({AMOUNT})\s*$",
            "debits": rf"^\s*(\d+)\s+Debit\(s\)\s+This\s+Period\s+({AMOUNT})\s*$",
            "close": rf"^\s*({DATE})\s+Ending\s+Balance\s+({AMOUNT})\s*$",
        }
        hits = {}
        for key, pattern in patterns.items():
            found = re.findall(pattern, table, re.M | re.I)
            if len(found) != 1:
                raise ValueError("missing, duplicate or malformed summary " + key)
            hits[key] = found[0]
        data.update(start=_date(hits["begin"][0]), opening=_cents(hits["begin"][1]),
                    closing=_cents(hits["close"][1]), credits=_cents(hits["credits"][1]),
                    debits=_cents(hits["debits"][1]), credit_count=int(hits["credits"][0]),
                    debit_count=int(hits["debits"][0]))
        if _date(hits["close"][0]) != end or not 20 <= (end-data["start"]).days <= 35:
            issues.append("summary dates inconsistent with statement ending")
        if data["credits"] < 0 or data["debits"] < 0:
            issues.append("unsupported negative gross flow")
    except (ValueError, IndexError) as exc:
        issues.append(str(exc))
    # Title is above the advertising panel. Product/account must come from the
    # actual Summary of Accounts row and repeated product-account heading.
    head = re.split(r"Online\s+Access", first, flags=re.I)[0]
    data["holder"] = head
    data["bank"] = _bank(first.split("Summary", 1)[0])
    account = re.search(r"Account\s+Type\s+Account\s+Number\s+Ending\s+Balance\s*\n"
                        rf"\s*(.+?)\s{{2,}}([Xx*\d]+)\s+({AMOUNT})\s*\n", first)
    if not account:
        issues.append("missing or ambiguous actual account-summary identity")
        data.update(account="", product="")
    else:
        data.update(account=account[2], product=_flat(account[1]))
        if len(re.sub(r"\D", "", data["account"])) < 4:
            issues.append("insufficient actual account identity")
        overview = re.split(r"Account\s+Summary", first, flags=re.I)[0]
        overview_rows = re.findall(rf"^\s*.+?\s{{2,}}[Xx*\d]+\s+({AMOUNT})\s*$", overview, re.M)
        if len(overview_rows) != 1:
            issues.append("multiple or ambiguous account overview rows")
        product_heading = re.findall(r"^\s*(.+?)\s+-\s+"+re.escape(data["account"])+r"\s*$", overview, re.M)
        if len(product_heading) != 1 or _flat(product_heading[0]) != data["product"]:
            issues.append("product/account heading differs from actual summary")
        if "closing" in data and _cents(account[3]) != data["closing"]:
            issues.append("account overview and summary closing balances differ")
        customer = re.search(r"Customer\s+Number:\s*([Xx*\d]+)", first)
        if not customer or customer[1] != data["account"]:
            issues.append("customer/account header mismatch")
    if not data["bank"]:
        issues.append("unidentified institution header")
    data["new"] = bool(re.search(r"^\s*Account\s+Activity\s*$", first, re.M | re.I))
    return data


def _ledger(block, data):
    issues, tx, daily = data["issues"], data["tx"], data["daily"]
    sections = defaultdict(list)
    totals = defaultdict(list)
    activity_ends = []
    activity_begins = []
    for p in block:
        section, anchors, date_edge = None, None, None
        for line in (p.layout or p.text).splitlines():
            s = _flat(line)
            title = re.sub(r" \(continued\)$", "", s, flags=re.I)
            if title in SECTIONS:
                section, anchors = title, None
                continue
            if s.startswith("Overdraft and Returned Item Fees"):
                section = None
            if not section:
                continue
            if section == "Account Activity":
                hs = [re.search(r"\b"+word+r"\b", line) for word in ("Debits", "Credits", "Balance")]
                if all(hs):
                    anchors = [m.end() for m in hs]
                    date_header = re.search(r"Post\s+Date", line)
                    date_edge = date_header.end() if date_header else None
                    continue
                dm = re.match(rf"^\s*({DATE})\s+", line)
                if dm and (date_edge is None or dm.start(1) > date_edge):
                    dm = None  # a date inside a wrapped description is not a posting
                if not dm:
                    # Wrapped descriptions are not postings. Amounts in numeric
                    # columns without a date, however, cannot be silently lost.
                    if anchors and any(abs(m.end()-a) <= 3 for m in re.finditer(AMOUNT, line) for a in anchors):
                        issues.append("undated numeric activity row")
                    continue
                if not anchors:
                    issues.append("activity missing column header")
                    continue
                vals = [None, None, None]
                for m in re.finditer(AMOUNT, line):
                    distances = [abs(m.end()-a) for a in anchors]
                    col = distances.index(min(distances))
                    if distances[col] <= 3:
                        if vals[col] is not None:
                            issues.append("duplicate activity column")
                        vals[col] = _cents(m[0])
                d = _date(dm[1])
                if re.search(r"\b(?:Beginning|Ending)\s+Balance\b", s):
                    if vals[:2] != [None, None] or vals[2] is None:
                        issues.append("malformed activity boundary")
                    (activity_begins if "Beginning" in s else activity_ends).append((d, vals[2]))
                    if "Ending" in s:
                        section = None
                elif (vals[0] is None) == (vals[1] is None) or vals[2] is None or any(v < 0 for v in vals[:2] if v is not None):
                    issues.append("malformed or unsupported activity amount")
                else:
                    tx.append((d, vals[1] or 0, vals[0] or 0, vals[2]))
                continue
            if section == "Daily Balances":
                pairs = list(PAIR.finditer(line))
                if re.search(DATE, line) and not pairs:
                    issues.append("malformed daily balance row")
                rest = PAIR.sub("", line)
                if pairs and rest.strip():
                    issues.append("unsupported daily balance syntax")
                for m in pairs:
                    d, amount = _date(m[1]), _cents(m[2])
                    if d in daily:
                        issues.append("duplicate daily balance date")
                    daily[d] = amount
                continue
            subtotal = re.search(rf"(\d+)\s+item\(s\)\s+totaling\s+({AMOUNT})\s*$", line)
            if subtotal:
                totals[section].append((int(subtotal[1]), _cents(subtotal[2])))
                continue
            if section == "Checks Cleared":
                hits = list(re.finditer(rf"\d+\*?\s+({DATE})\s+({AMOUNT})", line))
                if hits and re.sub(rf"\d+\*?\s+({DATE})\s+({AMOUNT})", "", line).strip():
                    issues.append("malformed cleared-check row")
                for m in hits:
                    sections[section].append((_date(m[1]), 0, _cents(m[2]), None))
                if re.search(DATE, line) and not hits:
                    issues.append("unparsed cleared check")
            elif re.match(rf"^\s*{DATE}\b", line):
                m = re.fullmatch(rf"\s*({DATE})\s+.+?\s+({AMOUNT})\s*", line)
                if not m:
                    issues.append("malformed section transaction amount")
                    continue
                a = _cents(m[2])
                if a < 0:
                    issues.append("unsupported negative section amount")
                cr = section in ("Deposits", "Electronic Credits")
                sections[section].append((_date(m[1]), a if cr else 0, 0 if cr else a, None))
    if not data["new"]:
        for section, rows in sections.items():
            total = (len(rows), sum(t[1]+t[2] for t in rows))
            if totals[section] != [total]:
                issues.append("section count/cent subtotal mismatch: " + section)
            tx.extend(rows)
        tx.sort(key=lambda t: t[0])
    elif "opening" in data:
        if activity_begins != [(data["start"], data["opening"])]:
            issues.append("missing/conflicting activity opening")
        if activity_ends != [(data["end"], data["closing"])]:
            issues.append("missing/conflicting activity closing")
        if any(a[0] > b[0] for a, b in zip(tx, tx[1:])):
            issues.append("nonchronological posting ledger")
    if "opening" not in data:
        return
    if (sum(t[1] for t in tx), sum(t[2] for t in tx), sum(t[1] > 0 for t in tx), sum(t[2] > 0 for t in tx)) != (
            data["credits"], data["debits"], data["credit_count"], data["debit_count"]):
        issues.append("ledger counts/credit/debit cents differ from summary")
    run, eod = data["opening"], {}
    for d, cr, db, bal in tx:
        if not data["start"] <= d <= data["end"]:
            issues.append("posting outside printed statement boundaries")
        run += cr-db
        if bal is not None and bal != run:
            issues.append("printed running balance differs to the cent")
        eod[d] = run
    if run != data["closing"] or data["opening"]+data["credits"]-data["debits"] != data["closing"]:
        issues.append("opening plus credits minus debits differs from closing")
    if not daily or eod != daily:
        issues.append("complete ledger EOD and every daily-table entry differ")
    data["eod"] = eod


def read_account_summary_file(pages, names):
    """None means unrelated format; recognized-but-bad returns REVIEW evidence."""
    if not pages:
        return None
    first = pages[0].layout or pages[0].text
    if not (HEADER.search(first) and re.search(r"Account\s+Summary", first)
            and re.search(r"Summary\s+of\s+Accounts", first)):
        return None
    blocks, current, global_issues = [], [], []
    if [p.page for p in pages] != list(range(1, len(pages)+1)):
        global_issues.append("source physical page sequence incomplete")
    for p in pages:
        text = p.layout or p.text
        h, n = HEADER.search(text), PAGE.search(text)
        if not h or not n or p.ocr:
            global_issues.append("unverified native page header or OCR page")
            if current:
                current.append(p)
            continue
        if int(n[1]) != 1 and not current:
            global_issues.append("statement first page unavailable")
        if int(n[1]) == 1:
            if current:
                blocks.append(current)
            current = []
        current.append(p)
    if current:
        blocks.append(current)
    records = []
    for block in blocks:
        text = block[0].layout or block[0].text
        h, n = HEADER.search(text), PAGE.search(text)
        if not h or not n:
            global_issues.append("missing statement first page")
            continue
        try:
            data = _summary(block)
            expected = int(n[2])
            if len(block) != expected:
                data["issues"].append("missing statement pages")
            for index, p in enumerate(block, 1):
                t = p.layout or p.text
                ph, pn = HEADER.search(t), PAGE.search(t)
                if len(HEADER.findall(t)) != 1 or len(PAGE.findall(t)) != 1:
                    data["issues"].append("duplicate or conflicting native page headers")
                if not ph or not pn or ph[1] != h[1] or (int(pn[1]), int(pn[2])) != (index, expected):
                    data["issues"].append("page sequence/count/statement-ending mismatch")
                # Continued and image pages identify the account beside holder;
                # check-image numbers are deliberately never identity candidates.
                if index > 1 and data["account"] and not re.search(r"\b"+re.escape(data["account"])+r"\s+Statement\s+Ending", t):
                    data["issues"].append("continuation-page account mismatch")
            _ledger(block, data)
            records.append(data)
        except (ValueError, KeyError, IndexError, ArithmeticError):
            global_issues.append("malformed or unsupported native statement")
    if not records:
        return [MonthResult(month=_date(HEADER.search(first)[1]).strftime("%Y-%m"), gross_deposits=None,
                            source_file=pages[0].file, financial_reconciled=False,
                            notes=["review conflict: malformed native account-summary file"])]
    if any(record["issues"] for record in records):
        # A bad supplied month is not an absent oldest-month waiver. Preserve
        # every row and fail this recognized file closed, even if its malformed
        # summary cannot supply a readable gross figure of its own.
        global_issues.append("one or more supplied native statements incomplete or conflicting")
    out = []
    for data in records:
        issues = data["issues"] + global_issues
        end = data["end"]
        start = data.get("start", end.replace(day=1))
        calendar_start = end.replace(day=1)
        calendar_end = end.replace(day=calendar.monthrange(end.year, end.month)[1])
        coverage_end = end
        bridge = None
        if end < calendar_end:
            candidates = [n for n in records if not n["issues"] and n.get("start") == end+dt.timedelta(days=1)
                          and n.get("opening") == data.get("closing") and len(data.get("account", "")) >= 4
                          and n.get("account") == data["account"] and n["bank"] == data["bank"]
                          and _title(n["holder"]) == _title(data["holder"]) and _title(data["holder"])]
            if len(candidates) == 1 and candidates[0]["end"] >= calendar_end:
                bridge = candidates[0]
                coverage_end = calendar_end
        complete = not issues and start <= calendar_start and coverage_end >= calendar_end
        if not complete and not issues:
            issues.append("calendar boundary coverage unavailable; no extrapolation")
        nd = None
        if complete:
            run, count = data["opening"], 0
            for offset in range((calendar_end-start).days+1):
                d = start+dt.timedelta(days=offset)
                if d in data["eod"]:
                    run = data["eod"][d]
                elif bridge and d > end:
                    # Adjacent complete ledger proves both posting and nonposting
                    # dates beyond this statement; never assume no activity.
                    run = bridge["eod"].get(d, run)
                count += d >= calendar_start and run < 0
            nd = count
        notes = ["native account-summary counts/credit/debit/net reconcile to the cent",
                 "every printed daily balance matches full posting ledger; nonposting dates carried from verified balances"] if complete else []
        if complete:
            notes.append(f"verified {len(data['tx'])} postings: {data['credit_count']} credits, {data['debit_count']} debits; "
                         f"{len(data['daily'])} printed EOD dates; {(calendar_end-calendar_start).days+1} calendar dates covered")
        if bridge and complete:
            notes.append("calendar end covered by adjacent complete statement opening and ledger; printed boundaries retained")
        notes += ["review conflict: native account-summary " + s for s in dict.fromkeys(issues)]
        product = data.get("product", "")
        business = bool(re.search(r"\b(?:BUSINESS|BUSIENSS|COMMERCIAL)\b", product, re.I))
        out.append(MonthResult(month=data["month"], gross_deposits=data.get("credits", None)/100 if "credits" in data else None,
            deposit_count=data.get("credit_count"), negative_days=nd, negative_days_complete=complete,
            confidence=.99 if complete else .75, bank=data["bank"], last4=re.sub(r"\D", "", data["account"])[-4:],
            holder_text_match=name_match(names, _title(data["holder"])) if names else "no",
            account_type="business" if business else "unclear", notes=notes,
            period_start=start.isoformat(), period_end=end.isoformat(), source_file=pages[0].file,
            financial_reconciled=not bool(issues), beginning_balance=data.get("opening", 0)/100 if "opening" in data else None,
            ending_balance=data.get("closing", 0)/100 if "closing" in data else None, activity_verified=complete))
    return out


def _title(head):
    """Left-side mailing title only, before marketing; exclude dated right header."""
    lines = []
    for line in head.splitlines():
        # Right panel begins at Managing Your Accounts; whitespace >10 separates
        # it from left mailing title. A left title must begin left of the panel.
        if len(line)-len(line.lstrip()) < 60:
            left = re.split(r"\s{10,}", line.lstrip())[0]
            if not re.search(r"^(?:P\.?O\.?\s+Box|PO\s+BOX|\d|Statement|Customer)", left, re.I):
                lines.append(_flat(left))
    return "\n".join(lines)
