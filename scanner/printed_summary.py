"""Strict, local printed-summary readers; no transaction or negative-day inference."""
from __future__ import annotations

import calendar
import datetime as dt
import re
from decimal import Decimal

# Unlike a search for amount-like substrings, full rows cannot accept partial cents.
NUMBER = r"\$?(?:(?:\d{1,3}(?:,\d{3})*|\d+)?\.\d{2})"
AMOUNT = rf"(?:-?{NUMBER}|{NUMBER}-|\({NUMBER}\))"
DATE = r"\d{1,2}/\d{1,2}/\d{2,4}"


def _cents(token):
    negative = token.startswith(("-", "(")) or token.endswith("-")
    value = int(Decimal(re.sub(r"[^\d.]", "", token)) * 100)
    return -value if negative else value


def _date(token):
    month, day, year = map(int, token.split("/"))
    return dt.date(year + 2000 if year < 100 else year, month, day)


def _rows(text):
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def _finish(values, issues):
    if all(values.get(key) is not None for key in ("beginning", "deposits", "debits", "ending")):
        if values["beginning"] + values["deposits"] - values["debits"] != values["ending"]:
            issues.append("printed summary credits/debits/net do not reconcile to the cent")
    else:
        issues.append("printed summary financial rows missing or malformed")
    values["reconciled"] = not issues
    values["issues"] = list(dict.fromkeys(issues))
    for key in ("beginning", "deposits", "debits", "ending"):
        if values.get(key) is not None:
            values[key] /= 100
    return values


def texas_gulf_summary(text):
    """The bank domain plus the exact single-account checking table are required.

    The table's explicit dates outrank a differently dated page header. Fee totals
    below the ending balance are disclosures, not additional debits. Nonzero
    service/interest rows are deliberately unsupported, not silently netted.
    """
    page = _rows(text.split("\f", 1)[0])
    product = re.search(r"^COMMERCIAL CHECKING Number of Enclosures \d+$", page, re.M | re.I)
    if not product:
        return None
    values = {"kind": "Texas Gulf Bank", "bank": "", "last4": "", "deposit_count": None}
    issues = []
    if len(re.findall(r"^COMMERCIAL CHECKING Number of Enclosures \d+$", page, re.M | re.I)) != 1:
        issues.append("duplicate printed account summary headers")
    if len(re.findall(r"^Ending Balance\b", page, re.M | re.I)) != 1:
        issues.append("duplicate or missing printed ending balance")
    if re.search(r"(?<![\w.@-])(?:www\.)?texasgulfbank\.com(?![\w.-])", page, re.I):
        values["bank"] = "Texas Gulf Bank"
    else:
        issues.append("printed summary bank identity unverified")
    ending = re.search(r"^Ending Balance (" + AMOUNT + r")$", page[product.end():], re.M | re.I)
    if not ending:
        issues.append("printed summary ending row missing or malformed")
        table = page[product.end():]
    else:
        table = page[product.end():product.end() + ending.end()]
    rows = table.strip().splitlines()
    patterns = [
        r"Account Number Acct Ending (\d{4}) Statement Dates (" + DATE + r") thru (" + DATE + r")",
        r"Previous Balance (" + AMOUNT + r") Days in the statement period (\d+)",
        r"(\d+) Deposits/Credits (" + AMOUNT + r") Average Ledger " + AMOUNT,
        r"(\d+) Checks/Debits (" + AMOUNT + r") Average Collected " + AMOUNT,
        r"Service Charge (" + AMOUNT + r")",
        r"Interest Paid (" + AMOUNT + r")",
        r"Ending Balance (" + AMOUNT + r")",
    ]
    matches = [re.fullmatch(pattern, line, re.I) for pattern, line in zip(patterns, rows)]
    if len(rows) != len(patterns) or len(matches) != len(patterns) or not all(matches):
        issues.append("printed summary rows unknown, duplicated, missing or malformed")
        return _finish(values, issues)
    identity, previous, credits, debits, service, interest, end = matches
    accounts = re.findall(r"Account Number Acct Ending (\d{4})\b", page, re.I)
    overview = re.findall(r"^Acct Ending (\d{4}) COMMERCIAL CHECKING (" + AMOUNT + r") \d+$", page, re.M | re.I)
    overview_rows = re.findall(r"^Acct Ending\b.*$", page, re.M | re.I)
    if (len(accounts) != 2 or set(accounts) != {identity[1]} or len(overview) != 1 or len(overview_rows) != 1
            or overview[0][0] != identity[1]):
        issues.append("printed summary account identity conflicts with account overview")
    else:
        values["last4"] = identity[1]
        if _cents(overview[0][1]) != _cents(end[1]):
            issues.append("printed summary ending conflicts with account overview")
    try:
        start, finish = _date(identity[2]), _date(identity[3])
        if not 20 <= (finish - start).days + 1 <= 35 or (finish - start).days + 1 != int(previous[2]):
            raise ValueError
        values.update(start=start, end=finish)
    except ValueError:
        issues.append("printed summary explicit period or day count invalid")
    values.update(beginning=_cents(previous[1]), deposits=_cents(credits[2]),
                  debits=_cents(debits[2]), ending=_cents(end[1]), deposit_count=int(credits[1]),
                  debit_count=int(debits[1]))
    if (values["deposits"] < 0 or values["debits"] < 0
            or (int(credits[1]) == 0 and values["deposits"] != 0)
            or (int(debits[1]) == 0 and values["debits"] != 0)):
        issues.append("printed summary count or flow sign invalid")
    if _cents(service[1]) or _cents(interest[1]):
        issues.append("nonzero service charge or interest requires review")
    return _finish(values, issues)


_HEADER = re.compile(r"\b([A-Za-z]+) (\d{1,2}), (\d{4}) Page (\d+) of (\d+)\b")
_MONTHS = {name.lower(): month for month, name in enumerate(calendar.month_name) if name}


def wells_combined_summaries(pages):
    """Segment only listed Initiate Business Checking summaries in combined packs.

    Require an exhaustive account overview and a matching, dated account-number
    header on the exact listed page for each account. Purchases/cards/transfers
    never identify an account. No transaction tables are merged or reconstructed.
    Return None for unrecognized/structurally ambiguous packs (legacy path).
    """
    if not pages or not re.search(r"Wells Fargo Combined Statement of Accounts", _rows(pages[0].text), re.I):
        return None
    overview_pages = [page for page in pages if re.search(r"^Summary of accounts$", _rows(page.layout or page.text), re.M | re.I)]
    if len(overview_pages) != 1:
        return None
    overview = _rows(overview_pages[0].layout or overview_pages[0].text)
    table = re.search(r"^Account Page Account number .*?\n(.*?)\nTotal deposit accounts ", overview, re.M | re.S | re.I)
    if not table:
        return None
    entries = []
    for row in table[1].splitlines():
        if row == "(Your primary account)":
            continue
        match = re.fullmatch(r"INITIATE BUSINESS CHECKING SM (\d+) (\d{4,}) (" + AMOUNT + r") (" + AMOUNT + r")", row, re.I)
        if not match:
            return None
        entries.append((int(match[1]), match[2], _cents(match[3]), _cents(match[4])))
    if len(entries) < 2 or len({entry[1] for entry in entries}) != len(entries):
        return None
    # Every activity summary must be accounted for, not just the first two.
    summary_pages = [page for page in pages if re.search(r"Statement\s+period\s+activity\s+summary", page.text, re.I)]
    if {page.page for page in summary_pages} != {entry[0] for entry in entries} or len(summary_pages) != len(entries):
        return None
    cover = _HEADER.search(_rows(pages[0].text))
    if not cover:
        return None
    records = []
    for page_no, account, expected_begin, expected_end in entries:
        page = next((page for page in summary_pages if page.page == page_no), None)
        layout = _rows(page.layout or page.text)
        header = _HEADER.search(layout)
        if not header or header.groups()[:3] != cover.groups()[:3] or int(header[4]) != page_no:
            return None
        products = list(re.finditer(r"^Initiate Business Checking SM$", layout, re.M | re.I))
        if len(products) != 1:
            return None
        block = re.split(r"^Transaction history\b", layout[products[0].start():], maxsplit=1, flags=re.M | re.I)[0]
        ids = re.findall(r"Statement period activity summary Account number: (\d{4,})(?: \(primary account\))?(?=\n|$)", block, re.I)
        if ids != [account] or len(re.findall(r"Statement period activity summary", layout, re.I)) != 1:
            return None
        values = {"kind": "Wells Fargo combined", "bank": "Wells Fargo", "last4": account[-4:], "deposit_count": None}
        issues = []
        def value(label):
            matches = re.findall(r"^" + label + r" (" + AMOUNT + r")(?: [A-Z].*)?$", block, re.M | re.I)
            occurrences = re.findall(r"^" + label + r"\b", block, re.M | re.I)
            if len(matches) != 1 or len(occurrences) != 1:
                issues.append("printed summary financial row missing, duplicate or malformed")
                return None
            return _cents(matches[0])
        # A separated debit minus is a column glyph in this format.
        block = re.sub(r"(?m)^(Withdrawals/Debits) - +(?=\$?\d)", r"\1 -", block, flags=re.I)
        values.update(beginning=value(r"Beginning balance on \d{1,2}/\d{1,2}"),
                      deposits=value(r"Deposits/Credits"), debits=value(r"Withdrawals/Debits"),
                      ending=value(r"Ending balance on \d{1,2}/\d{1,2}"))
        for line in block.splitlines():
            if re.search(AMOUNT, line) and not re.match(r"(?:Beginning balance on|Deposits/Credits|Withdrawals/Debits|Ending balance on)\b", line, re.I):
                issues.append("unrecognized printed summary amount row")
        if values["debits"] is not None:
            if values["debits"] > 0:
                issues.append("printed summary debit sign unverified")
            values["debits"] = abs(values["debits"])
        if values["deposits"] is not None and values["deposits"] < 0:
            issues.append("printed summary credit sign invalid")
        if values["beginning"] != expected_begin or values["ending"] != expected_end:
            issues.append("printed summary balances conflict with combined account overview")
        begins = re.findall(r"^Beginning balance on (\d{1,2}/\d{1,2})\b", block, re.M | re.I)
        ends = re.findall(r"^Ending balance on (\d{1,2}/\d{1,2})\b", block, re.M | re.I)
        try:
            if len(begins) != 1 or len(ends) != 1:
                raise ValueError
            finish = dt.date(int(header[3]), _MONTHS[header[1].lower()], int(header[2]))
            em, ed = map(int, ends[0].split("/"))
            bm, bd = map(int, begins[0].split("/"))
            start = dt.date(finish.year - ((bm, bd) > (finish.month, finish.day)), bm, bd)
            if (em, ed) != (finish.month, finish.day) or not 20 <= (finish - start).days + 1 <= 35:
                raise ValueError
        except (KeyError, ValueError):
            return None
        values.update(start=start, end=finish)
        if "(primary account)" in block.lower():
            values["primary"] = True
        summary = _finish(values, issues)
        text = "Wells Fargo\n" + header[0] + "\n" + block
        next_account_page = min((entry[0] for entry in entries if entry[0] > page_no),
                                default=max(p.page for p in pages) + 1)
        account_pages = [p for p in pages if page_no <= p.page < next_account_page]
        # Retain original numeric columns and continuation pages, never another
        # account's activity. Summary title remains separate from counterparties.
        activity_layout = "\f".join(p.layout or p.text for p in account_pages)
        records.append({"start": start, "end": finish, "text": text, "summary": summary,
                        "summary_ocr": page.ocr, "layout": activity_layout,
                        "activity_ocr": any(p.ocr for p in account_pages)})
    return records
