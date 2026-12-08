"""Josh's screening rules. Pure functions, no I/O."""
from __future__ import annotations
import datetime as dt
import math
import re
from dataclasses import dataclass, field, replace

MIN_AVG_DEPOSITS = 5000.0
NEG_DAYS_AVERAGE_CUTOFF = 15
MIN_MONTHS_PRESENT = 3  # ONLY the oldest of four may be absent
SAFETY_GROSS_ANY_MONTH = 15000.0


def _window(year: int, month: int, grace: bool) -> list[str]:
    anchor = year * 12 + month - 1 - int(grace)
    return [f"{(anchor-k)//12:04d}-{(anchor-k)%12+1:02d}" for k in (4, 3, 2, 1)]


def required_months(today: dt.date) -> list[str]:
    """ET calendar date: grace through the 5th inclusive; advance on the 6th."""
    return _window(today.year, today.month, today.day <= 5)


def accepted_windows(today: dt.date) -> list[list[str]]:
    old = required_months(today)
    return [old, _window(today.year, today.month, False)] if today.day <= 5 else [old]


def select_window(found: list[str], today: dt.date) -> list[str]:
    # Same deterministic coverage selection used by the live site's shared policy.
    return min(accepted_windows(today), key=lambda window: sum(m not in found for m in window))


_SUFFIX = re.compile(r"\b(llc|l l c|inc|incorporated|corp|corporation|co|company|ltd|lp|llp|pllc|pc|the|dba|d b a)\b")


def norm_name(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())
    return " ".join(_SUFFIX.sub(" ", s).split())


def name_match(candidates: list[str], text: str) -> str:
    """Match applicant names against the caller-supplied ACCOUNT TITLE text only."""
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
    month: str
    gross_deposits: float | None
    deposit_count: int | None = None
    negative_days: int | None = None
    negative_days_complete: bool = False
    confidence: float = 0.0
    bank: str = ""
    last4: str = ""
    holder_text_match: str = "no"
    account_type: str = "unclear"
    notes: list[str] = field(default_factory=list)
    period_start: str = ""
    period_end: str = ""
    source_file: str = ""
    financial_reconciled: bool | None = None
    negative_days_verified_minimum: int | None = None
    printed_primary: bool = False
    beginning_balance: float | None = None
    ending_balance: float | None = None
    native_combined: bool = False
    activity_verified: bool = False


@dataclass
class Decision:
    outcome: str
    status: str
    message: str
    missing_items: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


def month_label(ym: str) -> str:
    y, m = ym.split("-")
    return dt.date(int(y), int(m), 1).strftime("%B %Y")


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _readable(r: MonthResult) -> bool:
    return bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", r.month or "")) and _finite(r.gross_deposits) and r.gross_deposits >= 0 and _finite(r.confidence) and r.confidence >= 0.6


def _identity(r: MonthResult):
    return (bank_identity(r.bank), r.last4, r.period_start, r.period_end)


def bank_identity(bank: str) -> str:
    """Exact printed-name aliases only; never fuzzy-match different institutions."""
    label = " ".join(re.sub(r"[^a-z0-9]+", " ", (bank or "").casefold()).split())
    aliases = {
        "chase": "jpmorgan chase",
        "chase bank": "jpmorgan chase",
        "jpmorgan chase": "jpmorgan chase",
        "jpmorgan chase bank": "jpmorgan chase",
        "jpmorgan chase bank n a": "jpmorgan chase",
        "wells fargo": "wells fargo",
        "wells fargo bank": "wells fargo",
        "wells fargo bank n a": "wells fargo",
    }
    return aliases.get(label, label)


def _same_values(a: MonthResult, b: MonthResult) -> bool:
    return (abs(a.gross_deposits - b.gross_deposits) < 0.011 and
            a.account_type == b.account_type and a.holder_text_match == b.holder_text_match and
            (not (a.negative_days_complete and b.negative_days_complete) or a.negative_days == b.negative_days))


def primary_account_selection(months: list[MonthResult]):
    """Only a bank-designated primary with exhaustive continuous native evidence.

    Never rank accounts by credits, balances, or negative days. Both checking
    accounts remain in raw evidence; selecting one never aggregates transfers.
    """
    if len(months) < 6 or not all(r.native_combined and r.activity_verified
            and r.financial_reconciled is True and r.confidence >= .9
            and r.holder_text_match == 'yes' and r.account_type == 'business'
            and r.last4 and r.bank and _negative_valid(r) for r in months):
        return None
    if any(note.startswith('review conflict:') and note !=
           'review conflict: multiple accounts or statement periods for one month'
           for row in months for note in row.notes):
        return None
    groups = {}
    for r in months:
        groups.setdefault(r.month, []).append(r)
    if len(groups) < 3:
        return None
    accounts = None
    primary = None
    ordered = []
    for month in sorted(groups):
        rows = groups[month]
        ids = {(bank_identity(r.bank), r.last4) for r in rows}
        chosen = [r for r in rows if r.printed_primary]
        if (len(ids) != len(rows) or len(ids) < 2 or len(chosen) != 1
                or len({(r.source_file, r.period_start, r.period_end) for r in rows}) != 1):
            return None
        p = (bank_identity(chosen[0].bank), chosen[0].last4)
        if (accounts is not None and ids != accounts) or (primary is not None and primary != p):
            return None
        accounts, primary = ids, p
        ordered.append(rows)
    for previous, current in zip(ordered, ordered[1:]):
        for row in current:
            old = next(r for r in previous if (bank_identity(r.bank), r.last4) == (bank_identity(row.bank), row.last4))
            try:
                if (dt.date.fromisoformat(old.period_end) + dt.timedelta(days=1)
                        != dt.date.fromisoformat(row.period_start)):
                    return None
            except ValueError:
                return None
            if (not _finite(old.ending_balance) or not _finite(row.beginning_balance)
                    or abs(old.ending_balance - row.beginning_balance) > .001):
                return None
    selected = [r for r in months if (bank_identity(r.bank), r.last4) == primary]
    return selected, {'policy': 'printed primary account; all supplied combined accounts reconcile and continue across cycles',
                      'bank': selected[0].bank, 'account_last4': primary[1],
                      'other_accounts': sorted(a[1] for a in accounts if a != primary),
                      'other_account_flags_preserved': True,
                      'internal_transfers': 'not aggregated; selected-account printed gross credits are not independently verified external revenue'}


def resolve_months(months: list[MonthResult]) -> tuple[dict[str, MonthResult], list[str]]:
    """Deduplicate evidence, never silently select one of several accounts/periods."""
    selection = primary_account_selection(months)
    if selection:
        months = selection[0]
    groups = {}
    for r in months:
        if _readable(r):
            groups.setdefault(r.month, []).append(r)
    by, conflicts = {}, []
    for month, rows in groups.items():
        # A proven native read can supersede a weak fallback for the same account/period.
        rows = sorted(rows, key=lambda r: (r.financial_reconciled is True, r.confidence, r.negative_days_complete), reverse=True)
        first = rows[0]
        conflict = any(any(note.startswith("review conflict:") and not (selection and note ==
                           "review conflict: multiple accounts or statement periods for one month")
                           for note in row.notes) for row in rows)
        for other in rows[1:]:
            same_account = bank_identity(first.bank) == bank_identity(other.bank) and first.last4 == other.last4
            same_period = (first.period_start, first.period_end) == (other.period_start, other.period_end)
            if not same_account or not same_period:
                conflict = True
                break
            if _same_values(first, other):
                if not _negative_valid(first) and _negative_valid(other) and other.financial_reconciled is True and other.confidence >= 0.9:
                    first = replace(first, negative_days=other.negative_days, negative_days_complete=True)
                continue
            if first.financial_reconciled is True and other.financial_reconciled is not True and other.confidence < 0.9:
                continue
            conflict = True
            break
        if conflict:
            conflicts.append(month)
        else:
            by[month] = first
    return by, sorted(conflicts)


def _negative_valid(r: MonthResult) -> bool:
    n = r.negative_days
    limit = 35
    if r.period_start and r.period_end:
        try:
            limit = (dt.date.fromisoformat(r.period_end) - dt.date.fromisoformat(r.period_start)).days + 1
        except ValueError:
            return False
    return r.negative_days_complete is True and isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= limit


def decide(months: list[MonthResult], today: dt.date, name_candidates: list[str],
           unreadable_files: int = 0, any_statement_found: bool = True) -> Decision:
    all_by, conflicts = resolve_months(months)
    coverage = sorted(set(all_by) | set(conflicts))
    req = select_window(coverage, today)
    readable = {m: all_by[m] for m in req if m in all_by}
    missing = [m for m in req if m not in all_by and m not in conflicts]
    d = {"required_months": req, "accepted_windows": accepted_windows(today), "months_found": [m for m in req if m in coverage],
         "months_missing": missing, "avg_monthly_deposits": None, "negative_days_total": None,
         "negative_days_complete": False, "account_type": None}
    selection = primary_account_selection(months)
    if selection:
        d['account_selection'] = selection[1]
    if any(getattr(row, "native_terminal_conflict", False) for row in months):
        d["native_reader_incomplete"] = True
        return Decision("REVIEW", "REVIEW", "A supplied native statement is incomplete or conflicting; a person must review it.", detail=d)
    if any(m in req for m in conflicts):
        d["conflicting_months"] = [m for m in req if m in conflicts]
        return Decision("REVIEW", "REVIEW", "Conflicting or multiple account statements need a person to reconcile them.", detail=d)
    if not any_statement_found or not coverage:
        return Decision("REVIEW", "REVIEW", "Could not read the uploaded files as bank statements.", detail=d)

    if readable:
        vals = [readable[m].gross_deposits for m in sorted(readable)]
        avg, peak = sum(vals) / len(vals), max(vals)
        types = [r.account_type for r in readable.values()]
        matches = [r.holder_text_match for r in readable.values()]
        nm = "yes" if "yes" in matches else ("partial" if "partial" in matches else "no")
        if all(t == "business" for t in types):
            acct = "business"
        elif all(t in ("personal", "personal_dba") for t in types):
            acct = "personal_dba" if all(r.holder_text_match == "yes" for r in readable.values()) else "personal"
        else:
            acct = "unclear"
        complete = all(_negative_valid(r) for r in readable.values())
        known = sum(r.negative_days for r in readable.values() if _negative_valid(r))
        d.update(avg_monthly_deposits=round(avg, 2), min_month=round(min(vals), 2), max_month=round(peak, 2),
                 account_type=acct, business_name_match=nm, negative_days_total=known if complete else None,
                 negative_days_known_total=known, negative_days_complete=complete,
                 negative_days_average=known / len(readable) if complete else None)
        d["negative_days_by_month"] = {m: r.negative_days if _negative_valid(r) else None
                                       for m, r in readable.items()}

    # Coverage is independent of financial approval. ONLY the oldest can be optional.
    if missing and missing != req[:1]:
        items = [f"{month_label(m)} statement" for m in missing]
        return Decision("MISSING_ITEMS", "REVIEW", "Missing statements: " + ", ".join(items), missing_items=items, detail=d)
    if len(readable) < MIN_MONTHS_PRESENT:
        items = [f"{month_label(m)} statement" for m in missing]
        return Decision("MISSING_ITEMS", "REVIEW", "Missing statements: " + ", ".join(items), missing_items=items, detail=d)
    if unreadable_files:
        d["source_reader_incomplete"] = True
        return Decision("REVIEW", "REVIEW", "A supplied file could not be fully read; its contents need a person to verify them.", detail=d)
    if any(r.financial_reconciled is False or getattr(r, "incomplete", False) or
           any("incomplete" in note.lower() and note != "daily balances incomplete/unknown; negative-day coverage unverified" for note in r.notes) or
           ("read by AI reader" in r.notes and r.financial_reconciled is not True) for r in readable.values()):
        return Decision("REVIEW", "REVIEW", "Printed totals could not be reconciled; financial figures need a person.", detail=d)

    safety = peak >= SAFETY_GROSS_ANY_MONTH
    if acct == "personal" and nm == "no":
        if safety:
            return Decision("REVIEW", "REVIEW", "Personal-looking account with $15K+ month; needs a person.", detail=d)
        return Decision("DNQ_PERSONAL_BANK", "FAIL", "Personal bank account with no business name or DBA.", detail=d)
    if acct == "unclear" or (acct == "personal" and nm != "yes"):
        return Decision("REVIEW", "REVIEW", "Could not confirm the account title as a business account or personal account with DBA.", detail=d)
    if avg < MIN_AVG_DEPOSITS:
        if safety:
            return Decision("REVIEW", "REVIEW", "Low average but one $15K+ month; needs a person.", detail=d)
        return Decision("DNQ_LOW_REV", "FAIL", f"Average monthly deposits ${avg:,.0f} is under $5,000.", detail=d)
    # Selected actual statement months are the denominator; an absent optional
    # oldest month is never counted as a zero-negative month. A verified minimum
    # may prove failure, but can never establish a passing complete average.
    minimum_total = known
    for month, row in readable.items():
        minimum = row.negative_days_verified_minimum
        if (not _negative_valid(row) and row.financial_reconciled is True and row.confidence >= .9
                and "printed category credits/debits/net reconcile to the cent" in row.notes
                and "read by AI reader" not in row.notes and "read by OCR" not in row.notes
                and minimum == row.negative_days
                and _negative_valid(replace(row, negative_days=minimum, negative_days_complete=True))):
            minimum_total += minimum
    if minimum_total > NEG_DAYS_AVERAGE_CUTOFF * len(readable):
        return Decision("DNQ_NEG_DAYS", "FAIL",
                        f"Verified negative-balance days average more than {NEG_DAYS_AVERAGE_CUTOFF} "
                        f"per statement month across {len(readable)} months; the average must be no more than "
                        f"{NEG_DAYS_AVERAGE_CUTOFF}.", detail=d)
    if not complete:
        return Decision("REVIEW", "REVIEW", "Daily balances could not be fully read to count negative days.", detail=d)
    msg = "Pass" if not missing else "Pass with only the oldest month missing: " + month_label(missing[0])
    return Decision("PASS", "PASS", msg, detail=d)
