"""Verify AI-extracted facts against complete, authoritative physical page text.

No extraction, provider calls, file I/O, or applicant writes happen here. The
caller must supply the *unclipped original* text for every physical page. Python
cannot detect silent clipping performed before that boundary; explicit clipping
markers, missing pages, and blank/unsupported page blocks are rejected.

Example::

    rows, reasons = verify_source(facts, {1: original_page_text},
                                  ["Fictional Example LLC"], "fictional.pdf", 1)

A nonempty reasons list means the entire source is uncertifiable (rows == []).
Unknown AI fields, including confidence and negative-day counts, are not proof.

Optional ledger recovery accepts transaction_rows (date, amount, direction,
source_page, exact row quote, optional same-page direction_quote) and
transaction_evidence (all_rows_extracted, source_pages, credit_count,
debit_count, credit_count_quote, debit_count_quote). It requires bank-printed
direction counts, unique complete original row occurrences, verified direction
headings or explicit row direction, and exact credit/debit/ending cents. A
complete printed daily proof is preferred and does not depend on ledger claims.

An optional transaction_evidence.basis == 'printed_running' instead requires
an independently parsed, explicitly headed dated ledger with signed amounts,
every running balance, and dated opening/closing boundaries. Its account scope
must be explicit on each financial page. Unsupported layouts fail closed; short
account lifetimes cannot be represented as complete full-cycle EOD evidence.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from decimal import Decimal, InvalidOperation

from .rules import MonthResult, name_match


class _Reject(ValueError):
    pass


def _require(condition, code):
    if not condition:
        raise _Reject(code)


def _ws(text):
    return " ".join(text.split())


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _pages(value, actual, code):
    _require(isinstance(value, list) and bool(value), code)
    _require(all(_integer(p) and p in actual for p in value), code)
    _require(len(value) == len(set(value)), code)
    return set(value)


def _iso(value, code):
    _require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), code)
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise _Reject(code) from None


def _cents(value):
    _require(isinstance(value, (int, float)) and not isinstance(value, bool), "invalid_money")
    try:
        _require(math.isfinite(value), "invalid_money")
        number = Decimal(str(value))
        _require(number.is_finite() and number * 100 == (number * 100).to_integral_value(), "invalid_money")
        return int(number * 100)
    except (ValueError, OverflowError, InvalidOperation):
        raise _Reject("invalid_money") from None


# Decimal cents and signs are parsed, never rounded or stripped. In particular,
# parentheses, a trailing minus, and a minus before/after '$' stay negative.
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)?\.\d{2}"
_MONEY = rf"(?:\(\s*\$?\s*{_NUMBER}\s*\)|(?:-\s*\$?\s*|\$\s*-\s*|\$?\s*){_NUMBER}-?)"
_MONEY_RE = re.compile(rf"(?<![\w.,])({_MONEY})(?![\w.,\d-])")


def _token_cents(token):
    token = re.sub(r"\s+", "", token)
    negative = token.startswith(("-", "(", "$-")) or token.endswith("-")
    number = token.replace("$", "").replace(",", "").strip("()-")
    return (-1 if negative else 1) * int(Decimal(number) * 100)


_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
_MONTHS = {name.casefold(): i for i, name in enumerate(_MONTH_NAMES, 1)}
_MONTHS.update({name[:3].casefold(): i for i, name in enumerate(_MONTH_NAMES, 1)})
_MONTHS["sept"] = 9
_NAMED_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{4}}|/\d{{2}})?|{_NAMED_MONTH}\s*\d{{1,2}}(?:(?:,\s*|\s+)\d{{4}})?)"
_DATE_RE = re.compile(rf"(?<![\w/\d-])({_DATE})(?![\w/\d-])", re.I)
_PAIR_RE = re.compile(rf"(?<![\w/\d-])(?P<date>{_DATE})\s*(?:[|:]\s*|(?:ending\s+|ledger\s+)?balance\s*:?\s*)?(?P<money>{_MONEY})(?![\w.,\d-])", re.I)
_SHARED_MONTH_RANGE_RE = re.compile(rf"(?:Statement\s+Period\s*:?\s*)?({_NAMED_MONTH})\s*(\d{{1,2}})\s*[-–—]\s*(\d{{1,2}})\s*,\s*(\d{{4}})", re.I)


def _printed_date(token, start, end):
    """A local month/day must resolve to exactly one date in the printed cycle."""
    token = _ws(token)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
            day = dt.date.fromisoformat(token)
        elif "/" in token:
            parts = list(map(int, token.split("/")))
            month, day_number = parts[:2]
            year = parts[2] if len(parts) == 3 else None
            if year is not None and year < 100:
                years = [y for y in {start.year, end.year} if y % 100 == year]
            else:
                years = [year] if year is not None else sorted({start.year, end.year})
            choices = [dt.date(y, month, day_number) for y in years]
            choices = [d for d in choices if start <= d <= end]
            _require(len(choices) == 1, "date_not_in_period")
            day = choices[0]
        else:
            match = re.fullmatch(rf"({_NAMED_MONTH})\s*(\d{{1,2}})(?:(?:,\s*|\s+)(\d{{4}}))?", token, re.I)
            _require(match is not None, "invalid_printed_date")
            month = _MONTHS[match[1].rstrip(".").casefold()]
            years = [int(match[3])] if match[3] else sorted({start.year, end.year})
            choices = [dt.date(y, month, int(match[2])) for y in years]
            choices = [d for d in choices if start <= d <= end]
            _require(len(choices) == 1, "date_not_in_period")
            day = choices[0]
        _require(start <= day <= end, "date_not_in_period")
        return day
    except (ValueError, KeyError):
        raise _Reject("invalid_printed_date") from None


def _literal(value, text):
    # Identity is case-insensitive but literal; there is no bank alias/fuzzy list.
    return bool(re.search(r"(?<!\w)" + re.escape(_ws(value)) + r"(?!\w)", text, re.I))


def _quote(quote, pages, allowed):
    _require(isinstance(quote, dict), "invalid_quote")
    page, text = quote.get("page"), quote.get("text")
    _require(_integer(page) and page in allowed, "quote_page_invalid")
    _require(isinstance(text, str) and bool(_ws(text)), "invalid_quote")
    normalized = _ws(text)
    _require(normalized in _ws(pages[page]), "quote_not_found")
    return page, normalized


def _row_quote(row, pages, allowed):
    _require(isinstance(row, dict), "invalid_row")
    page, text = _quote({"page": row.get("source_page"), "text": row.get("quote")}, pages, allowed)
    _require(len(text) <= 600, "row_quote_too_broad")
    return page, text


_ACCOUNT_LINE = re.compile(r"\b(?:account\s*(?:number|no\.?|#)|acct\.?\s*(?:number|no\.?|#)|account\s+ending(?:\s+in)?)\s*[:#-]?\s*([\dXx*• \t-]+)", re.I)
_MASKED_LINE = re.compile(r"(?<!\w)(?:[Xx*•]{2,}[-\s]*)+(\d{4})(?!\d)")


def _account_ids(text):
    ids = []
    for match in _ACCOUNT_LINE.finditer(text):
        digits = re.sub(r"\D", "", match[1])
        if len(digits) >= 4:
            ids.append(digits[-4:])
    ids.extend(m[1] for m in _MASKED_LINE.finditer(text))
    return set(ids)


def _scopes(text, last4):
    """Separate numeric evidence under actual account-number headers, if present."""
    lines = text.splitlines(keepends=True)
    markers, offset = [], 0
    for line in lines:
        ids = _account_ids(line)
        _require(len(ids) <= 1, "ambiguous_account_scope")
        if ids:
            markers.append((offset, next(iter(ids))))
        offset += len(line)
    if not markers:
        return [text], False
    spans = [text[a:markers[i + 1][0] if i + 1 < len(markers) else len(text)]
             for i, (a, account) in enumerate(markers) if account == last4]
    return spans, True


_DAILY_HEADER = re.compile(r"^(?:(?:daily\s+(?:ending\s+|end.of.day\s+|ledger\s+)?balances?|ending\s+daily\s+balances?)(?:\s+(?:summary|information|table|history))?)(?:\s*[-:(]?\s*continued\s*\)?)?\s*:?$", re.I)
_STOP = re.compile(r"^(?:account\s+(?:activity|summary|transactions)|statement\s+summary|balance\s+summary|transaction\s+(?:details?|history)|transactions|activity\s+detail|deposits(?:\s+and\s+additions)?|withdrawals(?:\s+and\s+debits)?|checks(?:\s+paid)?|electronic\s+(?:credits|debits)|service\s+(?:fees|charges)|important\s+(?:information|messages)|disclosures)(?:\s*[-:(]?\s*continued\s*\)?)?\s*:?$", re.I)
_FINANCIAL_START = re.compile(r"\b(?:beginning balance|opening balance|account summary|statement summary|daily (?:ending |ledger )?balances?|transaction details?|transactions|deposits and additions|withdrawals and debits|payee|paid to)\b", re.I)
_HEADER_LABEL = re.compile(r"\b(?:account\s+(?:holder|title|name|owner)|primary\s+(?:holder|owner)|customer\s+name|prepared\s+for)\s*[:\n]", re.I)
_PRODUCT_LABEL = re.compile(r"\b(?:account\s+(?:product|type)|product\s+name)\s*[:\n]", re.I)
_BAD_IDENTITY = re.compile(r"\b(?:payee|paid to|payment to|merchant|counterparty|transaction|advertisement|offer|apply for)\b", re.I)


def _header_context(quote, page, product=False):
    _require(not _BAD_IDENTITY.search(quote), "identity_not_account_header")
    explicit = _PRODUCT_LABEL if product else _HEADER_LABEL
    source_lines = [_ws(line) for line in page.splitlines()]
    containing = [line for line in source_lines if quote in line]
    if containing:
        _require(any(not _BAD_IDENTITY.search(line) for line in containing), "identity_not_account_header")
    if explicit.search(quote) and any(explicit.match(line) and not _BAD_IDENTITY.search(line) for line in containing):
        return
    text = _ws(page)
    at = text.find(quote)
    first = _FINANCIAL_START.search(text)
    _require(first is None or at < first.start(), "identity_not_account_header")


def _bank_found(bank, text):
    if _literal(bank, text):
        return True
    compact = re.sub(r"[\s.,&-]", "", bank.casefold())
    # Only an exact compact bank name == a printed hostname label is supported.
    # 'Fictional Bank' -> fictionalbank.example, not 'similarbank.example'.
    hosts = re.findall(r"(?<![\w@])(?:https?://)?(?:www\.)?([a-z0-9-]+)\.(?:[a-z]{2,})(?:\.[a-z]{2,})?(?!\w)", text, re.I)
    return bool(compact and any(compact == host.casefold() for host in hosts))


def _identity_account_scope(quote, page_text, last4):
    normalized = _ws(page_text)
    markers = []
    for match in _ACCOUNT_LINE.finditer(normalized):
        digits = re.sub(r"\D", "", match[1])
        if len(digits) >= 4:
            markers.append((match.start(), digits[-4:]))
    if not markers or len({account for _, account in markers}) == 1:
        _require(not markers or markers[0][1] == last4, "identity_account_mismatch")
        return
    for occurrence in re.finditer(re.escape(quote), normalized):
        at = occurrence.start()
        following = [(pos, account) for pos, account in markers if pos >= at]
        previous = [(pos, account) for pos, account in markers if pos < at]
        if following and not _FINANCIAL_START.search(normalized[at:following[0][0]]):
            chosen = following[0][1]
        elif previous:
            chosen = previous[-1][1]
        else:
            continue
        if chosen == last4:
            return
    raise _Reject("identity_account_mismatch")


def _identity(statement, pages, allowed, start, end):
    bank, product, holders, last4 = (statement.get(k) for k in ("bank", "account_product", "account_names", "last4"))
    _require(isinstance(bank, str) and bool(_ws(bank)), "invalid_bank")
    _require(isinstance(product, str) and bool(_ws(product)), "invalid_product")
    _require(isinstance(holders, list) and bool(holders) and all(isinstance(h, str) and bool(_ws(h)) for h in holders), "invalid_holders")
    _require(isinstance(last4, str) and re.fullmatch(r"\d{4}", last4), "invalid_account")
    bank_page, bank_text = _quote(statement.get("bank_quote"), pages, allowed)
    _require(not _BAD_IDENTITY.search(bank_text), "bank_not_in_header")
    bank_lines = [_ws(line) for line in pages[bank_page].splitlines() if bank_text in _ws(line)]
    _require(not bank_lines or any(not _BAD_IDENTITY.search(line) and not _DATE_RE.match(line) and not _MONEY_RE.search(line) for line in bank_lines), "bank_not_in_header")
    _require(_bank_found(bank, bank_text), "bank_not_in_quote")
    product_page, product_text = _quote(statement.get("product_quote"), pages, allowed)
    _require(_literal(product, product_text), "product_not_in_quote")
    _header_context(product_text, pages[product_page], product=True)
    _identity_account_scope(product_text, pages[product_page], last4)
    holder_page, holder_text = _quote(statement.get("holder_quote"), pages, allowed)
    _require(all(_literal(h, holder_text) for h in holders), "holder_not_in_quote")
    _header_context(holder_text, pages[holder_page])
    _identity_account_scope(holder_text, pages[holder_page], last4)
    _, account_text = _quote(statement.get("account_quote"), pages, allowed)
    _require(_account_ids(account_text) == {last4}, "account_not_in_quote")
    _, period_text = _quote(statement.get("period_quote"), pages, allowed)
    shared = _SHARED_MONTH_RANGE_RE.fullmatch(period_text)
    if shared:
        # Both endpoint day numbers and their shared month/year are literal.
        endpoints = [_printed_date(f"{shared[1]} {shared[i]}, {shared[4]}", start, end) for i in (2, 3)]
        _require(endpoints == [start, end], "period_not_in_quote")
    else:
        dates = list(_DATE_RE.finditer(period_text))
        _require(len(dates) == 2, "period_not_in_quote")
        _require([_printed_date(m[1], start, end) for m in dates] == [start, end], "period_not_in_quote")
        separator = period_text[dates[0].end():dates[1].start()].strip()
        _require(re.fullmatch(r"(?:through|thru|to|[-–—])", separator, re.I) is not None and not _MONEY_RE.search(period_text), "period_not_printed_range")
    _require(not _BAD_IDENTITY.search(period_text), "period_not_in_quote")
    # Classification comes from the verified holder strings and actual named
    # product only. A transaction payee or an AI account_type cannot supply it.
    holder_names = " ; ".join(holders)
    business_holder = re.search(r"\b(?:LLC|L\s*\.\s*L\s*\.\s*C|Inc\.?|Incorporated|Corp\.?|Corporation|LLP|PLLC|Ltd\.?|DBA|D\s*\.\s*B\s*\.\s*A)\b", holder_names, re.I)
    business_product = re.search(r"\b(?:business|commercial)\b", product, re.I)
    personal_product = re.search(r"\b(?:personal|consumer|individual)\b", product, re.I)
    account_type = "business" if business_holder or business_product else ("personal" if personal_product else "unclear")
    return _ws(bank), _ws(product), holder_names, last4, account_type


_LABELS = {
    "beginning_balance": {"beginning balance", "opening balance", "previous balance", "balance at beginning of period", "balance beginning"},
    "ending_balance": {"ending balance", "closing balance", "new balance", "balance at end of period", "balance ending"},
    "total_deposits": {"total deposits", "total credits", "total additions", "deposits and additions", "total deposits and additions", "deposits and other credits", "total deposits and other credits", "deposits and credits", "total deposits and credits", "deposits", "credits"},
    "total_withdrawals": {"total withdrawals", "total debits", "withdrawals and debits", "total withdrawals and debits", "withdrawals and other debits", "total withdrawals and other debits", "checks and withdrawals", "checks and other debits", "withdrawals and deductions", "withdrawals", "debits"},
}
_COMPONENTS = {
    "deposit_component": {"deposits": "deposits", "cash deposits": "deposits", "checks deposited": "checks", "electronic credits": "electronic", "electronic deposits": "electronic", "other credits": "other", "interest paid": "interest", "interest earned": "interest"},
    "withdrawal_component": {"withdrawals": "withdrawals", "checks": "checks", "checks paid": "checks", "checks cleared": "checks", "electronic debits": "electronic", "electronic withdrawals": "electronic", "other debits": "other", "service fees": "fees", "service charges": "fees", "fees": "fees"},
}


def _label(value):
    return _ws(value).casefold().rstrip(":")


def _label_kind(label, kind):
    # A printed balance label may include its exact 'on/as of' date.
    base = re.split(r"\s+(?:on|as of)\s+", label, maxsplit=1)[0]
    if kind in _LABELS:
        return base in _LABELS[kind]
    return label in _COMPONENTS.get(kind, {})


def _summary_pairs(text):
    """Read familiar PRINTED summary labels independently, never transaction sums."""
    labels = set().union(*_LABELS.values(), *[set(v) for v in _COMPONENTS.values()])
    alternatives = "|".join(re.escape(s) for s in sorted(labels, key=len, reverse=True))
    pattern = re.compile(rf"^(?P<label>{alternatives})(?:\s+(?:on|as of)\s+{_DATE})?\s*:?\s+(?:\d+\s+)?(?P<amount>{_MONEY})\s*$", re.I)
    lines = [_ws(line) for line in text.splitlines()]
    active = True
    for i, line in enumerate(lines):
        if _DAILY_HEADER.fullmatch(line):
            active = False
        elif re.fullmatch(r"(?:account|statement|balance)\s+summary\s*:?", line, re.I):
            active = True
        elif _STOP.fullmatch(line):
            active = False
        if not active:
            continue
        match = pattern.fullmatch(line)
        if match is None and _label(line) in labels and i + 1 < len(lines):
            match = pattern.fullmatch(line + " " + lines[i + 1])
        if match:
            yield _label(match["label"]), _token_cents(match["amount"])


def _summary(statement, pages, scoped):
    rows = statement.get("summary_rows")
    _require(isinstance(rows, list) and bool(rows), "missing_summary")
    values = {}
    supplied = set()
    for row in rows:
        page, quote = _row_quote(row, pages, set(scoped))
        kind, label = row.get("kind"), row.get("label")
        _require(isinstance(kind, str) and kind in {*_LABELS, *_COMPONENTS}, "invalid_summary_kind")
        _require(isinstance(label, str) and bool(_ws(label)), "invalid_summary_label")
        normalized_label = _label(label)
        _require(_label_kind(normalized_label, kind), "summary_label_kind_mismatch")
        amount = _cents(row.get("amount"))
        _require(kind in ("beginning_balance", "ending_balance") or amount >= 0, "negative_activity_total")
        _require(any(quote in _ws(span) for span in scoped[page]), "account_scope_mismatch")
        pattern = re.compile(re.escape(_ws(label)) + rf"\s*:?\s+(?:\d+\s+)?({_MONEY})", re.I)
        match = pattern.fullmatch(quote)
        _require(match is not None and _token_cents(match[1]) == amount, "summary_amount_not_in_quote")
        bucket = values.setdefault(kind, {})
        _require(normalized_label not in bucket or bucket[normalized_label] == amount, "summary_conflict")
        bucket[normalized_label] = amount
        supplied.add((page, normalized_label, amount))

    original = []
    for page, spans in scoped.items():
        for span in spans:
            original.extend((page, label, amount) for label, amount in _summary_pairs(span))
    # Check originals, including conflicting totals the model omitted.
    original_values = {}
    for page, label, amount in original:
        original_values.setdefault(label, set()).add(amount)
    _require(all(len(v) == 1 for v in original_values.values()), "summary_conflict")
    for page, label, amount in supplied:
        base = re.split(r"\s+(?:on|as of)\s+", label, maxsplit=1)[0]
        _require((page, base, amount) in original, "summary_not_printed_summary")

    def single(kind):
        observed = {amount for _, label, amount in original if _label_kind(label, kind)}
        claimed = set(values.get(kind, {}).values())
        _require(len(observed) <= 1 and len(claimed) <= 1, "summary_conflict")
        if claimed:
            _require(claimed <= observed, "summary_conflict")
        return next(iter(claimed)) if claimed else None

    def total(kind, component):
        pieces = values.get(component, {})
        families = [_COMPONENTS[component][label] for label in pieces]
        _require(len(families) == len(set(families)), "ambiguous_summary_overlap")
        broad = "deposits" if component == "deposit_component" else "withdrawals"
        _require(broad not in families or len(pieces) == 1, "ambiguous_summary_overlap")
        overall = single(kind)
        if overall is not None:
            # Components are never added to an overall total.
            _require(not pieces or sum(pieces.values()) <= overall, "summary_conflict")
            return overall
        observed_total = {amount for _, label, amount in original
                          if _label_kind(label, kind) and label not in _COMPONENTS[component]}
        _require(not observed_total, "summary_total_omitted")
        _require(bool(pieces), "missing_summary_total")
        original_components = {(label, amount) for _, label, amount in original if label in _COMPONENTS[component]}
        _require(original_components == set(pieces.items()), "summary_component_omitted")
        return sum(pieces.values())

    begin, ending = single("beginning_balance"), single("ending_balance")
    credits = total("total_deposits", "deposit_component")
    debits = total("total_withdrawals", "withdrawal_component")
    _require(begin is not None and ending is not None, "missing_summary_balance")
    _require(begin + credits - debits == ending, "summary_does_not_reconcile")
    _require(all(math.isfinite(v / 100) for v in (begin, ending, credits, debits)), "invalid_money")
    return begin, ending, credits, debits


# These are explicit bank-printed omitted-date conventions, not a proximity
# regex joining 'balance' to an unrelated 'unchanged' somewhere in the text.
_CARRY = [
    r"(?:daily )?balances? (?:remain|are) unchanged (?:on|for) (?:dates|days) (?:not listed|not shown|omitted)(?: in (?:this|the) table)?",
    r"(?:daily )?balances? (?:are )?(?:shown|listed|provided) only (?:on|for) (?:dates|days) (?:on which|when|with) (?:the )?(?:daily )?balances? changes?",
    r"only (?:dates|days) (?:on which|when) (?:the )?(?:daily )?balances? changes? are (?:shown|listed)",
    r"(?:the )?daily balance is (?:shown|listed) only when it changes",
    r"if no balance is shown for a date, the previous day(?:'|’)?s balance applies",
    r"(?:this|the) table (?:shows|lists) only balance changes(?:; balances remain unchanged on dates not listed)?",
]
_CARRY_RE = re.compile("(?:" + "|".join(_CARRY) + r")[.]?", re.I)
_TABLE_COLUMNS = re.compile(r"(?:(?:date|day)\s+(?:(?:ending|ledger|daily)\s+)?balance\s*)+|date|(?:ending |ledger |daily )?balance", re.I)
_PAGE_FOOTER = re.compile(r"(?:page\s+)?\d+\s+(?:of|/)\s+\d+", re.I)


def _daily_original(scoped, start, end):
    printed, table_pages = [], set()
    active = False
    for page in sorted(scoped):
        for span in scoped[page]:
            pending = None
            for raw in span.splitlines():
                line = _ws(raw)
                if not line:
                    continue
                if _DAILY_HEADER.fullmatch(line):
                    _require(pending is None, "malformed_daily_table")
                    active = True
                    table_pages.add(page)
                    continue
                if _STOP.fullmatch(line):
                    _require(pending is None, "malformed_daily_table")
                    active = False
                    continue
                if not active:
                    continue
                if _TABLE_COLUMNS.fullmatch(line) or _PAGE_FOOTER.fullmatch(line) or _CARRY_RE.fullmatch(line):
                    continue
                # Account headers on a continuation page are not daily rows.
                if _account_ids(line):
                    continue
                if pending is not None:
                    money = _MONEY_RE.fullmatch(line)
                    _require(money is not None, "malformed_daily_table")
                    printed.append((page, _printed_date(pending, start, end), _token_cents(money[1])))
                    table_pages.add(page)
                    pending = None
                    continue
                dates = list(_DATE_RE.finditer(line))
                if not dates:
                    # Unknown financial rows must not disappear before the
                    # exact supplied/original equality and carry-forward proof.
                    _require(not (_MONEY_RE.search(line) or re.search(r"[$€£]|\d[.,]\d", line)), "malformed_daily_table")
                    continue
                if _DATE_RE.fullmatch(line):
                    pending = line
                    continue
                pairs = list(_PAIR_RE.finditer(line))
                remainder = _PAIR_RE.sub("", line).strip(" |")
                _require(bool(pairs) and not remainder and len(pairs) == len(dates), "malformed_daily_table")
                for match in pairs:
                    printed.append((page, _printed_date(match["date"], start, end), _token_cents(match["money"])))
                table_pages.add(page)
            _require(pending is None, "malformed_daily_table")
    _require(bool(printed), "missing_printed_daily_table")
    _require(len({day for _, day, _ in printed}) == len(printed), "duplicate_daily_date")
    return printed, table_pages


def _daily(statement, pages, scoped, start, end, begin, ending):
    evidence = statement.get("balance_evidence")
    _require(isinstance(evidence, dict), "invalid_balance_evidence")
    _require(evidence.get("basis") == "printed_daily" and evidence.get("all_rows_extracted") is True, "incomplete_daily_extraction")
    ev_pages = _pages(evidence.get("source_pages"), set(scoped), "invalid_balance_pages")
    _require(_iso(evidence.get("coverage_start"), "invalid_coverage") == start and _iso(evidence.get("coverage_end"), "invalid_coverage") == end, "incomplete_cycle_coverage")
    rows = statement.get("daily_balances")
    _require(isinstance(rows, list) and bool(rows), "missing_daily_balances")
    supplied = []
    for row in rows:
        page, quote = _row_quote(row, pages, ev_pages)
        day = _iso(row.get("date"), "invalid_daily_date")
        _require(start <= day <= end, "date_not_in_period")
        balance = _cents(row.get("balance"))
        _require(any(quote in _ws(span) for span in scoped[page]), "account_scope_mismatch")
        pairs = list(_PAIR_RE.finditer(quote))
        _require(not _PAIR_RE.sub("", quote).strip(" |"), "daily_quote_not_row")
        _require(any(_printed_date(m["date"], start, end) == day and _token_cents(m["money"]) == balance for m in pairs), "daily_value_not_in_quote")
        supplied.append((page, day, balance))
    _require(len({day for _, day, _ in supplied}) == len(supplied), "duplicate_daily_date")
    printed, table_pages = _daily_original(scoped, start, end)
    _require(table_pages == ev_pages, "daily_source_pages_incomplete")
    _require(set(supplied) == set(printed), "daily_rows_omitted_or_unprinted")
    dated = {day: balance for _, day, balance in supplied}
    days = (end - start).days + 1
    carry_text, carry_page = evidence.get("carry_forward_text"), evidence.get("carry_forward_page")
    carry = False
    if carry_text is not None or carry_page is not None:
        page, quote = _quote({"page": carry_page, "text": carry_text}, pages, ev_pages)
        _require(any(quote in _ws(span) for span in scoped[page]), "account_scope_mismatch")
        _require(_CARRY_RE.fullmatch(quote) is not None, "invalid_carry_forward_convention")
        carry = True
    if len(dated) != days:
        _require(carry, "daily_dates_incomplete_without_carry_forward")
        current = begin
        for i in range(days):
            day = start + dt.timedelta(days=i)
            current = dated.get(day, current)
            dated[day] = current
    _require(len(dated) == days and dated[end] == ending, "daily_ending_does_not_reconcile")
    return sum(value < 0 for value in dated.values()), len(printed), sorted(table_pages), carry


def _pagination(pages, allowed):
    markers = []
    for page in sorted(allowed):
        found = set((int(a), int(b)) for a, b in re.findall(r"\bPage\s+(\d+)\s+(?:of|/)\s+(\d+)\b", pages[page], re.I))
        _require(len(found) <= 1, "ambiguous_printed_pagination")
        if found:
            markers.append(next(iter(found)))
    if markers:
        totals = {total for _, total in markers}
        _require(len(totals) == 1, "printed_pages_incomplete")
        total = next(iter(totals))
        _require(total > 0 and [number for number, _ in markers] == list(range(1, total + 1)), "printed_pages_incomplete")


_DIRECTION_HEADINGS = {
    "credit": {"deposits", "credits", "deposits and additions", "deposits and credits", "deposits and other credits", "electronic credits", "other credits", "deposit transactions", "credit transactions"},
    "debit": {"withdrawals", "debits", "withdrawals and debits", "withdrawals and other debits", "checks", "checks paid", "checks cleared", "checks and withdrawals", "electronic debits", "other debits", "service fees", "service charges", "debit transactions"},
}


def _direction_heading(text):
    label = re.sub(r"\s*\(?continued\)?$", "", _label(text))
    for direction, headings in _DIRECTION_HEADINGS.items():
        if label in headings:
            return direction
    return None


def _ledger_original(scoped, start, end):
    """Bind direction to literal row words or a preceding printed section."""
    original = []
    for page in sorted(scoped):
        for span in scoped[page]:
            active = None
            heading = None
            amount_before_description = False
            for index, raw in enumerate(span.splitlines()):
                line = _ws(raw)
                if not line:
                    continue
                direction = _direction_heading(line)
                if direction:
                    active, heading = direction, line
                    amount_before_description = False
                    continue
                if _DAILY_HEADER.fullmatch(line) or _STOP.fullmatch(line):
                    active, heading = None, None
                    amount_before_description = False
                    continue
                if re.fullmatch(r"Date Amount Description", line, re.I):
                    amount_before_description = active is not None
                    continue
                dates = list(_DATE_RE.finditer(line))
                if not dates or dates[0].start() != 0:
                    continue
                money = list(_MONEY_RE.finditer(line))
                inline_match = re.match(r"\s+(credit|debit)\b\s*:?", line[dates[0].end():], re.I)
                inline = inline_match[1].casefold() if inline_match else None
                if active is None and inline is None:
                    continue
                _require(len(dates) == 1 and len(money) == 1, "ambiguous_transaction_row")
                if amount_before_description:
                    _require(not inline and bool(re.fullmatch(r"\s+", line[dates[0].end():money[0].start()]))
                             and bool(re.fullmatch(r"\s+\S.*", line[money[0].end():])), "ambiguous_transaction_row")
                else:
                    _require(money[0].end() == len(line), "ambiguous_transaction_row")
                _require(not inline or active is None or inline == active, "transaction_direction_conflict")
                direction = inline or active
                amount = _token_cents(money[0][1])
                _require(direction != "credit" or amount >= 0, "negative_credit_transaction")
                day = _printed_date(dates[0][1], start, end)
                original.append({"page": page, "occurrence": (page, index, span), "quote": line,
                                 "date": day, "amount": amount, "direction": direction,
                                 "heading": heading, "inline": inline})
    return original


def _printed_counts(text, direction):
    terms = (r"(?:deposits?(?:\s+and\s+(?:additions|credits))?|credits?|credit\s+transactions?)" if direction == "credit"
             else r"(?:withdrawals?(?:\s+and\s+(?:debits|other\s+debits))?|debits?|debit\s+transactions?)")
    patterns = [rf"(?:number\s+of\s+|total\s+number\s+of\s+|count\s+of\s+)?{terms}\s*(?:count|number)?\s*[:#]?\s+(\d+)",
                rf"(?:number\s+of\s+|total\s+number\s+of\s+|count\s+of\s+){terms}\s*[:#]?\s*(\d+)",
                rf"(\d+)\s+{terms}"]
    # The quote is a count row, or the actual summary count+money row. A bare
    # money total cannot be reinterpreted as an integer printed count.
    found = set()
    for pattern in patterns:
        match = re.fullmatch(pattern + rf"(?:\s+{_MONEY})?", text, re.I)
        if match:
            found.add(int(match[1]))
    return found


def _count_quote(quote, count, direction, pages, scoped):
    _require(_integer(count) and count >= 0, "invalid_printed_transaction_count")
    page, text = _quote(quote, pages, set(scoped))
    _require(len(text) <= 600 and any(text in _ws(span) for span in scoped[page]), "count_quote_invalid")
    found = _printed_counts(text, direction)
    _require(found == {count}, "transaction_count_not_in_quote")
    _require(any(_ws(line) == text for span in scoped[page] for line in span.splitlines()), "count_quote_not_row")
    originals = set()
    for spans in scoped.values():
        for span in spans:
            for line in span.splitlines():
                originals.update(_printed_counts(_ws(line), direction))
    _require(originals == {count}, "printed_transaction_count_conflict")


def _ledger(statement, pages, scoped, start, end, begin, ending, credits, debits):
    evidence = statement.get("transaction_evidence")
    _require(isinstance(evidence, dict) and evidence.get("all_rows_extracted") is True, "incomplete_transaction_extraction")
    ev_pages = _pages(evidence.get("source_pages"), set(scoped), "invalid_transaction_pages")
    counts = {}
    for direction in ("credit", "debit"):
        count = evidence.get(direction + "_count")
        _count_quote(evidence.get(direction + "_count_quote"), count, direction, pages, scoped)
        counts[direction] = count
    rows = statement.get("transaction_rows")
    _require(isinstance(rows, list), "invalid_transaction_rows")
    original = _ledger_original(scoped, start, end)
    _require({item["page"] for item in original} <= ev_pages, "transaction_source_pages_incomplete")
    consumed, verified = set(), []
    for row in rows:
        page, quote = _row_quote(row, pages, ev_pages)
        day = _iso(row.get("date"), "invalid_transaction_date")
        _require(start <= day <= end, "date_not_in_period")
        amount, direction = _cents(row.get("amount")), row.get("direction")
        _require(direction in ("credit", "debit"), "invalid_transaction_direction")
        choices = [(index, item) for index, item in enumerate(original)
                   if index not in consumed and (page, quote, day, amount, direction) ==
                   (item["page"], item["quote"], item["date"], item["amount"], item["direction"])]
        _require(bool(choices), "transaction_not_unique_printed_row")
        index, item = choices[0]
        direction_quote = row.get("direction_quote")
        if direction_quote is not None:
            proof_page, proof = _quote(direction_quote, pages, {page})
            _require(proof_page == page and (proof == item["heading"] or
                     (item["inline"] == direction and proof == quote)), "transaction_direction_not_in_quote")
        consumed.add(index)
        verified.append((day, abs(amount), direction))
    _require(len(consumed) == len(original), "transaction_rows_omitted")
    for direction, total in (("credit", credits), ("debit", debits)):
        amounts = [amount for _, amount, side in verified if side == direction]
        _require(len(amounts) == counts[direction], "transaction_count_mismatch")
        _require(sum(amounts) == total, "transaction_sum_mismatch")
    net = {}
    for day, amount, direction in verified:
        net[day] = net.get(day, 0) + (amount if direction == "credit" else -amount)
    current, daily = begin, {}
    for offset in range((end - start).days + 1):
        day = start + dt.timedelta(days=offset)
        current += net.get(day, 0)
        daily[day] = current
    _require(current == ending, "ledger_ending_does_not_reconcile")
    # If a sparse printed table exists, every original EOD is corroboration,
    # not a source of favorable rows for the model to select.
    if any(_DAILY_HEADER.fullmatch(_ws(line)) for spans in scoped.values() for span in spans for line in span.splitlines()):
        printed, _ = _daily_original(scoped, start, end)
        _require(all(daily[day] == amount for _, day, amount in printed), "ledger_printed_daily_conflict")
    return sum(amount < 0 for amount in daily.values()), len(verified), sorted(ev_pages), False


# Deliberately separate from the daily/count parsers: these column positions and
# two-money rows do not relax either established proof protocol. This is a small
# recognized text grammar, not OCR, an institution alias list, or an AI claim.
_RUN_DATE = rf"(?:\d{{2}}-\d{{2}}|{_DATE})"
_RUN_MONEY = rf"(?:\(\s*\$?\s*{_NUMBER}\s*\)|-\s*\$?\s*{_NUMBER}|\$\s*-\s*{_NUMBER}|\+\s*\$?\s*{_NUMBER}|\$?\s*{_NUMBER}(?:\s*-)?)"
_RUN_COLUMNS = re.compile(r"Date (?:Description|Transaction Detail) (?:Signed )?Amount (?:Running )?Balance", re.I)
_RUN_BOUNDARY = re.compile(rf"(?P<date>{_RUN_DATE})\s+(?P<label>Beginning|Opening|Ending|Closing) Balance\s+(?P<balance>{_RUN_MONEY})", re.I)
_RUN_ROW = re.compile(rf"(?P<date>{_RUN_DATE})\s+(?P<description>.+?)\s+(?P<amount>{_RUN_MONEY})\s+(?P<balance>{_RUN_MONEY})", re.I)
_RUN_DATED = re.compile(rf"^(?:{_RUN_DATE})(?=\s|$)", re.I)


def _running_date(token, start, end):
    if re.fullmatch(r"\d{2}-\d{2}", token):
        token = token.replace("-", "/")
    return _printed_date(token, start, end)


def _running_cents(token):
    return _token_cents(token.lstrip("+ "))


def _running_period(line, start, end):
    printed = list(_DATE_RE.finditer(line))
    try:
        valid = (len(printed) == 2 and
                 [_printed_date(m[1], start, end) for m in printed] == [start, end]
                 and not _MONEY_RE.search(line))
    except _Reject:
        valid = False
    _require(valid, "running_period_conflict")


def _running_scopes(statement, pages, start, end):
    """Inspect ALL supplied physical pages, not an AI-selected financial subset.

    This stricter grammar requires an explicit account-number marker on each
    financial page. Generic unnumbered disclosure pages may be outside a scope.
    No carry of account identity across an ambiguous page boundary is allowed.
    """
    scoped = {}
    claimed = set(statement["source_pages"])
    for page, text in sorted(pages.items()):
        # The existing general quote grammar also recognizes masked references.
        # Here only a complete explicit account-number header can start a block;
        # a reference embedded in a payee row must never move that row's scope.
        for raw in text.splitlines():
            line = _ws(raw)
            if _account_ids(line):
                _require(_ACCOUNT_LINE.fullmatch(line) is not None, "running_ambiguous_account_marker")
        spans, marked = _scopes(text, statement["last4"])
        # _scopes intentionally starts at the account marker. Its excluded page
        # prefix must not contain transactions that this alternate proof misses.
        for raw in text.splitlines() if marked else ():
            if _account_ids(raw):
                break
            line = _ws(raw)
            if re.match(r"Statement Period\b", line, re.I):
                _running_period(line, start, end)
                continue
            _require(not (_RUN_DATED.match(line) or _MONEY_RE.search(line)
                          or _RUN_COLUMNS.fullmatch(line)
                          or re.search(r"[$€£]|\d[.,]\d", line)), "running_unscoped_financial_prefix")
        if not marked:
            financial = any(_RUN_DATED.match(_ws(line)) or _MONEY_RE.search(line)
                            or _RUN_COLUMNS.fullmatch(_ws(line))
                            or re.search(r"[$€£]|\d[.,]\d", line) for line in text.splitlines())
            _require(not financial, "running_account_scope_missing")
            continue
        if spans:
            _require(page in claimed, "running_source_page_omitted")
            scoped[page] = spans
    _require(bool(scoped), "running_account_scope_missing")
    return scoped


def parse_running_ledger(scoped, start, end):
    """Pure exhaustive parser for recognized account-scoped physical text spans.

    Rows preserve source page, ordinal occurrence, normalized complete row,
    date, signed integer cents and printed running cents. Boundaries retain
    their actual dates. Nothing before an opening date is synthesized as zero.
    Unknown financial lines, wraps, missing per-page columns and second ledger
    sections are unsupported, never skipped. The caller validates identity,
    complete original pages, scope, summary and all AI row occurrences.
    """
    rows, table_pages = [], set()
    opening = closing = None
    for page in sorted(scoped):
        for span in scoped[page]:
            columns = False
            for ordinal, raw in enumerate(span.splitlines()):
                line = _ws(raw)
                if not line:
                    continue
                if _RUN_COLUMNS.fullmatch(line):
                    _require(closing is None, "running_second_ledger_section")
                    columns = True
                    table_pages.add(page)
                    continue
                boundary = _RUN_BOUNDARY.fullmatch(line)
                if boundary:
                    _require(columns, "running_columns_missing")
                    value = (_running_date(boundary["date"], start, end),
                             _running_cents(boundary["balance"]))
                    if boundary["label"].casefold() in ("beginning", "opening"):
                        _require(opening is None and not rows and closing is None, "running_boundary_conflict")
                        opening = value
                    else:
                        _require(opening is not None and closing is None, "running_boundary_conflict")
                        closing = value
                    table_pages.add(page)
                    continue
                if _RUN_DATED.match(line):
                    _require(columns and opening is not None and closing is None, "running_row_outside_boundaries")
                    match = _RUN_ROW.fullmatch(line)
                    _require(match is not None, "malformed_running_row")
                    description = match["description"]
                    _require(not (_MONEY_RE.search(description) or _DATE_RE.search(description)
                                  or re.search(r"[$€£]|[+\-()]$", description)), "ambiguous_running_row")
                    day = _running_date(match["date"], start, end)
                    amount = _running_cents(match["amount"])
                    _require(amount != 0, "running_zero_amount_unsupported")
                    rows.append({"page": page, "occurrence": (page, ordinal, span),
                                 "quote": line, "date": day, "amount": amount,
                                 "direction": "credit" if amount > 0 else "debit",
                                 "balance": _running_cents(match["balance"])})
                    table_pages.add(page)
                    continue
                # Only explicit, independently parsed structural rows may be
                # skipped, even outside the table. A second section containing
                # monetary activity cannot disappear from this proof.
                counts = any(_printed_counts(line, side) for side in ("credit", "debit"))
                if counts:
                    continue
                if _account_ids(line):
                    _require(not _MONEY_RE.search(line), "malformed_running_row")
                    continue
                if _PAGE_FOOTER.fullmatch(line):
                    continue
                if re.match(r"Statement Period\b", line, re.I):
                    _running_period(line, start, end)
                    continue
                if list(_summary_pairs(line)):
                    _require(opening is None or closing is not None, "running_unexpected_summary")
                    continue
                financial = (_MONEY_RE.search(line) or _DATE_RE.search(line)
                             or re.search(r"[$€£]|\d[.,]\d", line))
                _require(not financial, "running_unrecognized_financial_row")
                _require(opening is None or closing is not None, "running_unrecognized_ledger_line")
    _require(opening is not None and closing is not None, "running_boundaries_missing")
    _require(opening[0] <= closing[0], "running_boundary_conflict")
    return {"rows": rows, "source_pages": table_pages, "opening": opening, "closing": closing}


def _running_ledger(statement, pages, start, end, begin, ending, credits, debits):
    evidence = statement["transaction_evidence"]
    _require(evidence.get("all_rows_extracted") is True, "incomplete_transaction_extraction")
    scoped = _running_scopes(statement, pages, start, end)
    parsed = parse_running_ledger(scoped, start, end)
    ev_pages = _pages(evidence.get("source_pages"), set(scoped), "invalid_transaction_pages")
    _require(ev_pages == parsed["source_pages"], "running_source_pages_incomplete")
    # A full-cycle MonthResult has no way to express days before account opening
    # or after closure. Preserve the printed dates and refuse that false claim.
    _require(parsed["opening"][0] == start, "running_opening_date_not_cycle_start")
    _require(parsed["closing"][0] == end, "running_closing_date_not_cycle_end")
    _require(parsed["opening"][1] == begin and parsed["closing"][1] == ending,
             "running_boundary_summary_conflict")
    original = parsed["rows"]
    rows = statement.get("transaction_rows")
    _require(isinstance(rows, list), "invalid_transaction_rows")
    consumed = set()
    for row in rows:
        page, quote = _row_quote(row, pages, ev_pages)
        day = _iso(row.get("date"), "invalid_transaction_date")
        amount = _cents(row.get("amount"))
        _require("running_balance" in row, "running_balance_missing")
        balance = _cents(row["running_balance"])
        direction = row.get("direction")
        choices = [index for index, item in enumerate(original) if index not in consumed and
                   (page, quote, day, amount, direction, balance) ==
                   (item["page"], item["quote"], item["date"], item["amount"], item["direction"], item["balance"])]
        _require(bool(choices), "running_not_unique_printed_row")
        if row.get("direction_quote") is not None:
            _, proof = _quote(row["direction_quote"], pages, {page})
            _require(proof == quote, "running_direction_quote_invalid")
        consumed.add(choices[0])
    _require(len(consumed) == len(original), "running_rows_omitted")
    current, last_day, net = begin, start, {}
    for item in original:
        _require(last_day <= item["date"] <= end, "running_dates_out_of_order")
        current += item["amount"]
        _require(current == item["balance"], "running_balance_mismatch")
        last_day = item["date"]
        net[last_day] = net.get(last_day, 0) + item["amount"]
    _require(current == ending, "running_ending_mismatch")
    count_fields = ("credit_count", "debit_count", "credit_count_quote", "debit_count_quote")
    has_counts = any(key in evidence for key in count_fields)
    for side, total in (("credit", credits), ("debit", debits)):
        amounts = [abs(item["amount"]) for item in original if item["direction"] == side]
        _require(sum(amounts) == total, "running_transaction_sum_mismatch")
        if has_counts:
            _count_quote(evidence.get(side + "_count_quote"), evidence.get(side + "_count"), side, pages, scoped)
            _require(evidence[side + "_count"] == len(amounts), "transaction_count_mismatch")
        observed = set()
        for spans in scoped.values():
            for span in spans:
                for line in span.splitlines():
                    observed.update(_printed_counts(_ws(line), side))
        _require(not observed or observed == {len(amounts)}, "printed_transaction_count_conflict")
    current, negative = begin, 0
    for offset in range((end - start).days + 1):
        day = start + dt.timedelta(days=offset)
        current += net.get(day, 0)
        negative += current < 0
    _require(current == ending, "running_ending_mismatch")
    return negative, len(original), sorted(ev_pages), False


def verify_source(evidence: dict, page_texts: dict[int, str], names: list[str],
                  source: str, total_pages: int) -> tuple[list[MonthResult], list[str]]:
    """Return separate verified account/cycle rows, or [], sanitized reason codes.

    Periods are printed 20–35-day cycles, assigned by their midpoint like the
    existing readers, not constrained to full calendar months. A source is
    atomic: even one unverified statement prevents every row from certification.
    """
    try:
        _require(_integer(total_pages) and total_pages > 0, "invalid_total_pages")
        _require(isinstance(source, str) and bool(source.strip()), "invalid_source")
        _require(isinstance(names, list) and all(isinstance(n, str) for n in names), "invalid_names")
        _require(isinstance(page_texts, dict), "invalid_page_texts")
        actual = set(range(1, total_pages + 1))
        _require(all(_integer(p) for p in page_texts) and set(page_texts) == actual, "physical_pages_missing_or_invalid")
        for text in page_texts.values():
            _require(isinstance(text, str) and bool(text.strip()), "blank_or_unsupported_page")
            _require(not re.search(r"\[(?:[^\]]*\b(?:clipped|truncated|unreadable|unsupported|incomplete)\b[^\]]*)\]|<\s*(?:clipped|truncated|unreadable|unsupported)\s*>|\x00", text, re.I), "clipped_or_unsupported_page")
        _require(isinstance(evidence, dict), "invalid_evidence")
        _require(evidence.get("partial") is False, "source_partial")
        _require(_pages(evidence.get("pages_read"), actual, "pages_read_incomplete_or_invalid") == actual, "pages_read_incomplete_or_invalid")
        statements = evidence.get("statements")
        _require(isinstance(statements, list) and bool(statements), "missing_statements")
        declared_accounts = {s.get("last4") for s in statements if isinstance(s, dict) and isinstance(s.get("last4"), str)}
        covered_pages = set()
        for statement in statements:
            if isinstance(statement, dict) and isinstance(statement.get("source_pages"), list):
                covered_pages.update(p for p in statement["source_pages"] if _integer(p))
        for page, text in page_texts.items():
            ids = _account_ids(text)
            _require(ids <= declared_accounts, "undeclared_source_account")
            financial = any(_DAILY_HEADER.fullmatch(_ws(line)) or
                            re.fullmatch(r"(?:account|statement|balance)\s+summary\s*:?", _ws(line), re.I)
                            or (_DATE_RE.match(_ws(line)) and _MONEY_RE.search(line))
                            for line in text.splitlines())
            _require(not (financial or ids) or page in covered_pages, "statement_source_page_omitted")
        result, identities = [], []
        for i, statement in enumerate(statements, 1):
            try:
                _require(isinstance(statement, dict), "invalid_statement")
                allowed = _pages(statement.get("source_pages"), actual, "invalid_statement_pages")
                _pagination(page_texts, allowed)
                start = _iso(statement.get("period_start"), "invalid_period")
                end = _iso(statement.get("period_end"), "invalid_period")
                _require(20 <= (end - start).days + 1 <= 35, "incomplete_or_invalid_printed_cycle")
                bank, product, holders, last4, account_type = _identity(statement, page_texts, allowed, start, end)
                scoped = {}
                for page in sorted(allowed):
                    spans, has_markers = _scopes(page_texts[page], last4)
                    _require(bool(spans), "statement_page_account_mismatch")
                    if not has_markers:
                        others = [s for s in statements if isinstance(s, dict) and s is not statement
                                  and s.get("last4") != last4 and isinstance(s.get("source_pages"), list)
                                  and page in s["source_pages"]]
                        _require(not others, "ambiguous_account_scope")
                    scoped[page] = spans
                begin, ending, credits, debits = _summary(statement, page_texts, scoped)
                proof_basis = "printed daily"
                try:
                    negative, printed_count, daily_pages, carry = _daily(statement, page_texts, scoped, start, end, begin, ending)
                except _Reject as daily_error:
                    eligible = {"invalid_balance_evidence", "missing_daily_balances", "daily_dates_incomplete_without_carry_forward"}
                    _require(str(daily_error) in eligible and isinstance(statement.get("transaction_evidence"), dict), str(daily_error))
                    basis = statement["transaction_evidence"].get("basis")
                    if basis == "printed_running":
                        negative, printed_count, daily_pages, carry = _running_ledger(statement, page_texts, start, end, begin, ending, credits, debits)
                        proof_basis = "printed-running transaction"
                    else:
                        _require(basis in (None, "printed_counts"), "unsupported_transaction_basis")
                        negative, printed_count, daily_pages, carry = _ledger(statement, page_texts, scoped, start, end, begin, ending, credits, debits)
                        proof_basis = "printed-count transaction"
                mid = start + (end - start) / 2
                notes = ["read by verified AI backup",
                         f"all physical source pages verified: {total_pages}/{total_pages}",
                         "identity verified from literal bank, product, holder, account and period quotes",
                         f"printed summary reconciles exactly in cents: {begin} + {credits} - {debits} = {ending}",
                         f"all {printed_count} {proof_basis} rows verified on physical pages {','.join(map(str, daily_pages))}",
                         f"EOD coverage verified: {start.isoformat()} through {end.isoformat()}; {(end-start).days+1} days; ending ties exactly in cents"]
                if carry:
                    notes.append("omitted dates use a same-page bank-printed carry-forward convention")
                row = MonthResult(month=f"{mid.year:04d}-{mid.month:02d}", gross_deposits=credits / 100,
                                  negative_days=negative, negative_days_complete=True, confidence=.95,
                                  bank=bank, last4=last4, holder_text_match=name_match(names, holders),
                                  account_type=account_type, notes=notes, period_start=start.isoformat(),
                                  period_end=end.isoformat(), source_file=source, financial_reconciled=True,
                                  beginning_balance=begin / 100, ending_balance=ending / 100,
                                  activity_verified=True)
                row.native_periods_complete = False  # verified AI is never native evidence
                row.incomplete = False
                result.append(row)
                identities.append((bank.casefold(), last4, start, end))
            except _Reject as error:
                return [], [f"statement_{i}:{error}"]
        for i, (bank, last4, start, end) in enumerate(identities):
            for other_bank, other_last4, other_start, other_end in identities[i + 1:]:
                if (bank, last4) == (other_bank, other_last4):
                    _require(max(start, other_start) > min(end, other_end), "ambiguous_overlapping_account_periods")
        return result, []
    except _Reject as error:
        return [], [str(error)]
    except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
        # Never include source text, applicant identity, filenames, exception
        # payloads, or provider secrets in an error returned to the caller.
        return [], ["invalid_evidence"]
