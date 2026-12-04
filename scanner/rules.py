"""Josh's screening rules. Pure functions, no I/O. Everything here is unit tested."""
from __future__ import annotations
import datetime as dt
import os
import re
from dataclasses import dataclass, field

MIN_AVG_DEPOSITS = 5000.0       # under this average = DNQ low rev
NEG_DAYS_FAIL = 10              # this many negative days (total across the months) = DNQ
MIN_MONTHS_PRESENT = 3          # one missing month is OK
SAFETY_GROSS_ANY_MONTH = 15000.0  # a month at/above this can never be DNQ low rev / personal
NEG_UNKNOWN_POLICY = os.environ.get("NEG_UNKNOWN_POLICY", "review")  # review | pass


def required_months(today: dt.date) -> list[str]:
    """Last 4 full calendar months. The window rolls on the 3rd and is held all month.
    Dec 2 -> Jul..Oct. Dec 3 -> Aug..Nov."""
    y, m = today.year, today.month
    if today.day < 3:  # still on last month's window
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    out = []
    for k in range(4, 0, -1):  # 4 months ending the month before (y, m)
        yy, mm = y, m - k
        while mm <= 0:
            yy -= 1
            mm += 12
        out.append(f"{yy:04d}-{mm:02d}")
    return out


_SUFFIX = re.compile(r"\b(llc|l l c|inc|incorporated|corp|corporation|co|company|ltd|lp|llp|pllc|pc|the|dba|d b a)\b")


def norm_name(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = _SUFFIX.sub(" ", s)
    return " ".join(s.split())


def name_match(candidates: list[str], text: str) -> str:
    """yes / partial / no : does any applicant business name / DBA show up in the statement text."""
    t = " " + norm_name(text) + " "
    best = "no"
    for c in candidates:
        n = norm_name(c)
        if not n:
            continue
        if f" {n} " in t:
            return "yes"
        toks = [w for w in n.split() if len(w) > 2]
        if toks:
            hit = sum(1 for w in toks if f" {w} " in t)
            if hit == len(toks):
                return "yes"
            if hit / len(toks) >= 0.6:
                best = "partial"
    return best


@dataclass
class MonthResult:
    month: str                      # YYYY-MM
    gross_deposits: float | None
    deposit_count: int | None = None
    negative_days: int | None = None
    negative_days_complete: bool = False
    confidence: float = 0.0
    bank: str = ""
    last4: str = ""
    holder_text_match: str = "no"
    account_type: str = "unclear"   # business | personal | unclear
    notes: list[str] = field(default_factory=list)
    deposits_reconciled: bool = True   # False when the deposit figure was not checked against the statement


@dataclass
class Decision:
    outcome: str            # PASS | DNQ_PERSONAL_BANK | DNQ_LOW_REV | DNQ_NEG_DAYS | MISSING_ITEMS | REVIEW
    status: str             # PASS | FAIL | REVIEW  (what the site acts on)
    message: str
    missing_items: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


def month_label(ym: str) -> str:
    y, m = ym.split("-")
    return dt.date(int(y), int(m), 1).strftime("%B %Y")


def _prefer(new: MonthResult, old: MonthResult) -> bool:
    """True when new is the row to keep for this month. A reconciled read beats a guess;
    otherwise higher confidence, then the larger gross (one account, not an average of duplicates)."""
    if bool(new.deposits_reconciled) != bool(old.deposits_reconciled):
        return bool(new.deposits_reconciled)
    if new.confidence != old.confidence:
        return new.confidence > old.confidence
    return (new.gross_deposits or 0) > (old.gross_deposits or 0)


def decide(months: list[MonthResult], today: dt.date, name_candidates: list[str],
           unreadable_files: int = 0, any_statement_found: bool = True) -> Decision:
    req = required_months(today)
    by = {}
    for r in months:
        # one row per month: never average duplicate accounts or a second copy of the same file
        if r.month in req and (r.month not in by or _prefer(r, by[r.month])):
            by[r.month] = r
    readable = {k: v for k, v in by.items() if v.gross_deposits is not None and v.confidence >= 0.6}
    missing = [m for m in req if m not in readable]
    d = {"required_months": req, "months_found": sorted(readable), "months_missing": missing}

    if not any_statement_found or (not readable and not by):
        return Decision("REVIEW", "REVIEW",
                        "Could not read the uploaded files as bank statements.", detail=d)
    if len(readable) < MIN_MONTHS_PRESENT:
        items = [f"{month_label(m)} statement" for m in missing]
        return Decision("MISSING_ITEMS", "REVIEW",
                        "Missing statements: " + ", ".join(items), missing_items=items, detail=d)

    vals = [readable[m].gross_deposits for m in sorted(readable)]
    avg = sum(vals) / len(vals)
    peak = max(vals)
    d.update(avg_monthly_deposits=round(avg, 2), min_month=round(min(vals), 2), max_month=round(peak, 2))

    # account type across files: any business = business. All personal = personal.
    types = [readable[m].account_type for m in readable]
    if "business" in types:
        acct = "business"
    elif types and all(t == "personal" for t in types):
        acct = "personal"
    else:
        acct = "unclear"
    matches = [readable[m].holder_text_match for m in readable]
    nm = "yes" if "yes" in matches else ("partial" if "partial" in matches else "no")
    d.update(account_type=acct, business_name_match=nm)

    # A deposit figure we could not check is not a basis for PASS or for a hard fail.
    if any(not readable[m].deposits_reconciled for m in readable):
        d["deposits_reconciled"] = False
        return Decision("REVIEW", "REVIEW",
                        "Deposit totals could not be reconciled to the printed statement figures.", detail=d)

    safety = peak >= SAFETY_GROSS_ANY_MONTH
    # 1) personal bank with no DBA / business name on it
    if acct == "personal" and nm == "no":
        if safety:
            return Decision("REVIEW", "REVIEW", "Personal-looking account with $15K+ month; needs a person.", detail=d)
        return Decision("DNQ_PERSONAL_BANK", "FAIL", "Personal bank account with no business name or DBA.", detail=d)
    if acct == "unclear" and nm == "no":
        return Decision("REVIEW", "REVIEW", "Could not tell if this is a business account.", detail=d)

    # 2) low revenue (gross deposits, deposit sources are never questioned)
    if avg < MIN_AVG_DEPOSITS:
        if safety:
            return Decision("REVIEW", "REVIEW", "Low average but one $15K+ month; needs a person.", detail=d)
        return Decision("DNQ_LOW_REV", "FAIL", f"Average monthly deposits ${avg:,.0f} is under $5,000.", detail=d)

    # 3) negative days. Unknown is not zero: an incomplete read is REVIEW, never a rejection
    # and never a pass that assumed the missing days were positive.
    complete = all(readable[m].negative_days_complete and readable[m].negative_days is not None for m in readable)
    if not complete:
        d.update(negative_days_total=None, negative_days_complete=False)
        if NEG_UNKNOWN_POLICY == "review":
            return Decision("REVIEW", "REVIEW", "Daily balances could not be fully read to count negative days.", detail=d)
    else:
        known = sum(int(readable[m].negative_days) for m in readable)
        d.update(negative_days_total=known, negative_days_complete=True)
        if known >= NEG_DAYS_FAIL:
            return Decision("DNQ_NEG_DAYS", "FAIL", f"{known} negative-balance days (limit is under {NEG_DAYS_FAIL}).", detail=d)

    msg = "Pass"
    if missing:
        msg = "Pass with one month missing: " + ", ".join(month_label(m) for m in missing)
    return Decision("PASS", "PASS", msg, detail=d)
