"""Offline source-ledger adapters. No I/O, account selection, or policy decisions.

The only supported adapter is Navy Federal's numbered, summary-table / signed
running-balance statement. Recognition is not a claim to support other banks.
Adapters preserve physical order and emit SourceAccount records; verification of
all postings, boundaries and integer-cent equations is shared. A recognized but
unproved file is terminal, never a fallback or an inferred zero-activity account.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from .rules import MonthResult, name_match

NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"
MONEY = rf"(?:-?\$?{NUM}(?:[ \t]{{0,2}}-)?|\(\$?{NUM}\))"
AMOUNT = re.compile(MONEY)
ACCOUNT = r"[Xx*\d]{4,}"
FULLDATE = r"\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})"
PERIOD = re.compile(rf"({FULLDATE})\s*(?:-|–|through|thru|to)\s*({FULLDATE})", re.I)
PAGE = re.compile(r"\bPage\s+(\d+)\s+of\s+(\d+)\b", re.I)
PRODUCT = re.compile(r"\b(?:checking|savings|money\s+market)\b", re.I)
ACCOUNT_HEADER = re.compile(rf"^(.+?)\s+-\s+({ACCOUNT})(?:\s+\((Continued(?:\s+from\s+previous\s+page)?)\))?$", re.I)
DATED = re.compile(r"^\s*(\d{1,2})[-/](\d{1,2})(?=\s)\s+(.+)$")
INDEX = re.compile(rf"(\d{{1,2}})[-/](\d{{1,2}})\s+(ACH|POS)\s+({MONEY})(?=\s|$)", re.I)


def _flat(value):
    return " ".join(value.split())


def _cents(value):
    value = value.strip()
    if not re.fullmatch(MONEY, value):
        raise ValueError("malformed signed amount")
    if value.startswith('-') and value.endswith('-'):
        raise ValueError("doubly signed amount")
    sign = -1 if value.startswith(('-', '(')) or value.endswith('-') else 1
    return sign * int(Decimal(re.sub(r"[^\d.]", "", value)) * 100)


def _date(value):
    m, d, y = map(int, value.split('/'))
    return dt.date(y + 2000 if y < 100 else y, m, d)


def _posting(m, d, start, end):
    dates = []
    for year in {start.year, end.year}:
        try:
            value = dt.date(year, int(m), int(d))
        except ValueError:
            continue
        if start <= value <= end:
            dates.append(value)
    if len(dates) != 1:
        raise ValueError("posting date invalid or outside source period")
    return dates[0]


@dataclass
class SourceRow:
    date: dt.date
    description: str  # internal only: never exported in evidence
    amount: int | None
    balance: int | None
    page: int


@dataclass
class SourceAccount:
    account: str
    product: str
    opening: int
    credits: int
    debits: int
    closing: int
    ytd: int
    rows: list[SourceRow] = field(default_factory=list)
    ledger_pages: list[int] = field(default_factory=list)
    items: list[tuple] = field(default_factory=list)
    closed: bool = False
    no_activity_printed: bool = False
    balances: dict = field(default_factory=dict)
    opening_date: dt.date | None = None
    closing_date: dt.date | None = None


@dataclass
class SourceStatement:
    start: dt.date | None = None
    end: dt.date | None = None
    holder: str = ''
    accounts: list[SourceAccount] = field(default_factory=list)
    physical_pages: list[int] = field(default_factory=list)
    bank: str = 'Navy Federal Credit Union'
    adapter: str = 'navy_federal_summary_running_balance_v1'


def verify_account(account, statement):
    """Common ledger proof: no tolerances, deduplication, date sorting or bridging."""
    if min(account.credits, account.debits, account.ytd) < 0:
        raise ValueError("negative gross summary component")
    if account.opening + account.credits - account.debits != account.closing:
        raise ValueError("printed summary cent equation mismatch")
    if len(account.rows) < 2:
        raise ValueError("missing explicit opening/ending ledger boundaries")
    opening, ending = account.rows[0], account.rows[-1]
    if (_flat(opening.description).lower() not in ('beginning balance', 'opening balance')
            or _flat(ending.description).lower() not in ('ending balance', 'closing balance')
            or opening.amount is not None or ending.amount is not None
            or opening.balance != account.opening or ending.balance != account.closing):
        raise ValueError("ledger boundaries differ from printed summary")
    if not statement.start <= opening.date <= ending.date <= statement.end:
        raise ValueError("account boundary outside source period")
    # A dated zero opening is explicit evidence of a later account start. Never
    # fabricate preceding days or infer a start from the first transaction.
    if opening.date > statement.start and account.opening != 0:
        raise ValueError("later opening boundary has nonzero previous balance")
    if ending.date != statement.end and not account.closed:
        raise ValueError("early ending boundary without explicit account closure")
    if ending.date != statement.end and account.closed and account.closing != 0:
        raise ValueError("closed account has nonzero printed closing balance")
    account.opening_date, account.closing_date = opening.date, ending.date
    running, credits, debits = account.opening, 0, 0
    net, expected_items = defaultdict(int), Counter()
    previous = opening.date
    for row in account.rows[1:-1]:
        if row.amount is None or row.balance is None or re.search(r'\b(?:beginning|opening|ending|closing)\s+balance\b', row.description, re.I):
            raise ValueError("missing/extra boundary or incomplete posting")
        if not previous <= row.date <= ending.date:
            raise ValueError("reordered or outside-account posting date")
        previous = row.date
        running += row.amount
        if running != row.balance:
            raise ValueError("posted row running balance mismatch")
        credits += max(row.amount, 0)
        debits += max(-row.amount, 0)
        net[row.date] += row.amount
        if re.match(r'POS\s+Debit\b', row.description, re.I):
            expected_items[(row.date, 'POS', -row.amount)] += 1
        elif re.match(r'Paid\s+To\s*-', row.description, re.I):
            expected_items[(row.date, 'ACH', -row.amount)] += 1
    if (credits, debits, running) != (account.credits, account.debits, account.closing):
        raise ValueError("all posted credit/debit cents or ending balance mismatch")
    if account.no_activity_printed and (len(account.rows) != 2 or credits or debits):
        raise ValueError("printed no-transactions marker conflicts with postings")
    if Counter(account.items) != expected_items:
        raise ValueError("Items Paid inventory differs from complete posted ACH/POS rows")
    running = account.opening
    for offset in range((ending.date - opening.date).days + 1):
        date = opening.date + dt.timedelta(days=offset)
        running += net.get(date, 0)
        account.balances[date] = running
    if running != account.closing:
        raise ValueError("daily reconstruction ending mismatch")


class NavyFederalAdapter:
    """Verified printer schema, not a bank-agnostic heuristic transaction parser."""

    @staticmethod
    def recognizes(texts):
        joined = '\n'.join(texts)
        brand = re.search(r'navyfederal\.org|Navy\s+Federal|\bNFCU\b', joined, re.I)
        return bool(brand and (re.search(r'Summary\s+of\s+your\s+deposit\s+accounts', joined, re.I)
                              or re.search(r'Transaction\s+Detail.*Amount\s*\(\$\).*Balance\s*\(\$\)', joined, re.I)))

    @staticmethod
    def summary(text, source):
        lines = [x for x in text.splitlines() if x.strip()]
        headings = [i for i, x in enumerate(lines) if _flat(x).lower() == 'summary of your deposit accounts']
        if len(headings) != 1:
            raise ValueError("missing/duplicate printed account inventory")
        i = headings[0] + 1
        header = []
        while i < len(lines) and not PRODUCT.search(_flat(lines[i])):
            header.append(_flat(lines[i]).lower())
            i += 1
            if len(header) > 3:
                raise ValueError("unrecognized summary column header")
        h = ' '.join(header)
        if not (re.fullmatch(r'(?:previous|beginning) deposits/ withdrawals/ ending ytd balance credits debits balance dividends', h)
                or re.fullmatch(r'(?:previous|beginning) balance deposits/credits withdrawals/debits ending balance ytd dividends', h)):
            raise ValueError("unrecognized/reordered summary columns")
        product = None
        totals = None
        while i < len(lines):
            s = _flat(lines[i])
            hit = re.fullmatch(rf'({ACCOUNT}|Totals)\s+({MONEY})\s+({MONEY})\s+({MONEY})\s+({MONEY})\s+({MONEY})', s, re.I)
            if hit:
                values = [_cents(x) for x in hit.groups()[1:]]
                if hit[1].lower() == 'totals':
                    totals = values
                    i += 1
                    break
                if product is None or len(re.sub(r'\D', '', hit[1])) < 4:
                    raise ValueError("missing account product/visible identity")
                if any(a.account == hit[1] for a in source.accounts):
                    raise ValueError("duplicate summary account")
                source.accounts.append(SourceAccount(hit[1], product, *values))
            elif PRODUCT.search(s) and not re.search(r'\d|\$', s):
                product = s
            else:
                raise ValueError("unparsed summary account or amount")
            i += 1
        if not source.accounts or totals is None:
            raise ValueError("incomplete account inventory or totals")
        if [sum(getattr(a, key) for a in source.accounts) for key in ('opening', 'credits', 'debits', 'closing', 'ytd')] != totals:
            raise ValueError("printed combined account totals mismatch")
        return lines, i

    def read_cycle(self, pages, texts, source):
        # Parse account inventory before validation so a later failure preserves
        # all supplied accounts as conflicts, including a missing savings ledger.
        lines, after_summary = self.summary(texts[0], source)
        periods = PERIOD.findall(texts[0])
        if len(periods) != 1:
            raise ValueError("ambiguous/missing source statement period")
        source.start, source.end = map(_date, periods[0])
        if not 1 <= (source.end - source.start).days + 1 <= 35:
            raise ValueError("invalid source statement period length")
        source.physical_pages = [p.page for p in pages]
        accesses, holders = [], []
        for i, text in enumerate(texts):
            if PAGE.findall(text) != [(str(i + 1), str(len(pages)))]:
                raise ValueError("missing/duplicate/reordered declared physical pages")
            if sum(_flat(x).lower() == 'statement period' for x in text.splitlines()) != 1:
                raise ValueError("missing/duplicate source statement period caption")
            if PERIOD.findall(text) != periods:
                raise ValueError("physical page source period conflict")
            ids = re.findall(r'\bAccess\s+No\.\s*([\dXx*]+)\b', text, re.I)
            if len(ids) != 1:
                raise ValueError("missing/duplicate source membership identity")
            accesses.extend(ids)
            header_text = '\n'.join(x for x in text.splitlines() if x.strip())
            header_text = '\n'.join(header_text.splitlines()[:7])
            titles = re.findall(r'^[ \t]*For[ \t]+([^\n]+?)[ \t]*$', header_text, re.M | re.I)
            # First-page marketing 'For toll-free ...' is not an account title.
            if i:
                if len(titles) != 1:
                    raise ValueError("missing/ambiguous continuation account title")
                holders.append(_flat(titles[0]))
        if len(set(accesses)) != 1 or not holders or len(set(holders)) != 1:
            raise ValueError("source account-title/membership identity conflict")
        source.holder = holders[0]
        prefix = lines[:next(i for i, x in enumerate(lines) if _flat(x).lower() == 'summary of your deposit accounts')]
        if not any(_flat(x[:100]) == source.holder for x in prefix):
            raise ValueError("cover mailing title differs from continuation title")
        if any(DATED.match(x) or AMOUNT.search(x) or ACCOUNT_HEADER.fullmatch(_flat(x)) for x in prefix):
            raise ValueError("unclassified financial content before summary")
        current = None
        pending = None
        prefixed = None
        columns = None
        mode = None
        started = []
        disclosure = False
        index_header = False

        def finish():
            nonlocal pending
            if pending is not None:
                if pending.balance is None:
                    raise ValueError("incomplete wrapped posting or boundary")
                current.rows.append(pending)
                pending = None

        def ended():
            row = pending if pending is not None else (current.rows[-1] if current and current.rows else None)
            return bool(row and re.fullmatch(r'(?:Ending|Closing)\s+Balance', row.description, re.I))

        for page_index, text in enumerate(texts):
            if page_index == 0:
                body = lines[after_summary:]
            else:
                body = [x for x in text.splitlines() if x.strip()]
                # All six continuation header fields are mandatory and scoped
                # to this physical page, never filtered globally from the body.
                keep = []
                header_counts = Counter()
                for line in body:
                    s = _flat(line)
                    key = ('page' if PAGE.fullmatch(s) else
                           'period' if s.lower() == 'statement period' else
                           'dates' if PERIOD.fullmatch(s) else
                           'access' if re.fullmatch(r'Access\s+No\.\s*[\dXx*]+', s, re.I) else
                           'statement' if s.lower() == 'statement of account' else
                           'holder' if s == 'For ' + source.holder else None)
                    if key is not None and not keep:
                        header_counts[key] += 1
                    else:
                        keep.append(line)
                if header_counts != Counter(dict.fromkeys(('page', 'period', 'dates', 'access', 'statement', 'holder'), 1)):
                    raise ValueError("unclassified/incomplete continuation page header")
                body = keep
                columns = None
                if mode == 'items':
                    index_header = False
            for line in body:
                s = _flat(line)
                if not s:
                    continue
                if mode == 'voucher':
                    if DATED.match(line) or AMOUNT.search(line) or ACCOUNT_HEADER.fullmatch(s) or re.search(r'Transaction\s+Detail', s, re.I):
                        raise ValueError("unclassified ledger row on cover voucher")
                    continue
                ah = ACCOUNT_HEADER.fullmatch(s)
                if ah:
                    if disclosure or prefixed is not None:
                        raise ValueError("account header after disclosure or orphan numeric fragment")
                    matches = [a for a in source.accounts if a.account == ah[2] and a.product.lower() == _flat(ah[1]).lower()]
                    if len(matches) != 1:
                        raise ValueError("ledger account/product absent from printed inventory")
                    new = matches[0]
                    if ah[3]:
                        if new is not current or ended() or not new.ledger_pages or new.ledger_pages[-1] == pages[page_index].page:
                            raise ValueError("duplicate/reordered/invalid account continuation")
                    else:
                        if current is not None and not ended():
                            raise ValueError("previous account missing ending boundary")
                        finish()
                        if new in started or new is not source.accounts[len(started)]:
                            raise ValueError("duplicate/reordered account sections")
                        started.append(new)
                    current = new
                    current.ledger_pages.append(pages[page_index].page)
                    columns, mode = None, 'ledger'
                    continue
                if re.fullmatch(r'Disclosure\s*(?:•\s*)?Information', s, re.I):
                    if disclosure or prefixed is not None or not ended():
                        raise ValueError("premature/duplicate disclosure section")
                    finish()
                    disclosure, mode = True, 'disclosure'
                    continue
                if mode == 'disclosure':
                    if DATED.match(line) or AMOUNT.search(line) or ACCOUNT_HEADER.fullmatch(s) or re.search(r'Summary\s+of\s+your|Transaction\s+Detail', s, re.I):
                        raise ValueError("unclassified financial content after disclosure")
                    continue
                if s.lower() in ('checking', 'savings', 'money market'):
                    if prefixed is not None or (current is not None and not ended()):
                        raise ValueError("product section interrupts incomplete account")
                    continue
                if s.startswith('REMITTANCE RECEIVED AFTER STATEMENT PERIOD'):
                    if page_index != 0 or prefixed is not None or pending and pending.balance is None:
                        raise ValueError("unproved cover voucher boundary")
                    mode = 'voucher'
                    continue
                if re.fullmatch(r'Items\s+Paid(?:\s+\(Continued(?:\s+from\s+previous\s+page)?\))?', s, re.I):
                    if prefixed is not None or not ended():
                        raise ValueError("Items Paid before complete ledger ending")
                    finish()
                    mode, index_header = 'items', False
                    continue
                if re.fullmatch(r'Average Daily Balance\s*-\s*Current Cycle:\s*' + MONEY, s, re.I):
                    if not ended() or prefixed is not None:
                        raise ValueError("average balance before account ending")
                    continue
                if s.lower() == 'account closed':
                    if not ended() or current.closed:
                        raise ValueError("premature/duplicate account closure marker")
                    current.closed = True
                    continue
                if s.lower() == 'no transactions this period':
                    if mode != 'ledger' or current.no_activity_printed or pending is None or pending.balance is None or not re.fullmatch(r'(?:Beginning|Opening)\s+Balance', pending.description, re.I):
                        raise ValueError("orphan/duplicate no-transactions marker")
                    current.no_activity_printed = True
                    continue
                if mode == 'items':
                    if re.fullmatch(r'(?:Date Item Amount\(\$\))(?: Date Item Amount\(\$\))?', s, re.I):
                        if index_header:
                            raise ValueError("duplicate Items Paid header")
                        index_header = True
                        continue
                    hits = list(INDEX.finditer(s))
                    if not index_header or not hits or INDEX.sub('', s).strip():
                        raise ValueError("unparsed Items Paid inventory row")
                    for hit in hits:
                        amount = _cents(hit[4])
                        if amount < 0:
                            raise ValueError("negative Items Paid inventory amount")
                        current.items.append((_posting(hit[1], hit[2], source.start, source.end), hit[3].upper(), amount))
                    continue
                header = re.fullmatch(r'\s*Date\s+(?:Transaction\s+Detail|Description)\s+Amount\s*\(\$\)\s+Balance\s*\(\$\)\s*', line, re.I)
                if header:
                    if mode != 'ledger' or columns is not None or not current.ledger_pages or current.ledger_pages[-1] != pages[page_index].page:
                        raise ValueError("orphan/duplicate transaction columns")
                    date_col = re.search(r'Date', line, re.I)
                    amount_col = re.search(r'Amount\s*\(\$\)', line, re.I)
                    balance_col = re.search(r'Balance\s*\(\$\)', line, re.I)
                    columns = (date_col.start(), date_col.end(), amount_col.start(), amount_col.end(), balance_col.start(), balance_col.end())
                    continue
                if mode != 'ledger' or columns is None or current is None:
                    raise ValueError("unclassified financial section or missing native columns")
                # Financial values are admitted only at the printed column right
                # edges. Description/reference numbers never create postings.
                money_hits = [h for h in AMOUNT.finditer(line) if h.end() >= columns[2] - 12]
                amount_hit = [h for h in money_hits if abs(h.end() - columns[3]) <= 6]
                balance_hit = [h for h in money_hits if abs(h.end() - columns[5]) <= 6]
                if len(amount_hit) > 1 or len(balance_hit) > 1 or len(money_hits) != len(amount_hit) + len(balance_hit):
                    raise ValueError("ambiguous/out-of-column numeric row")
                amount = _cents(amount_hit[0].group()) if amount_hit else None
                balance = _cents(balance_hit[0].group()) if balance_hit else None
                cut = min((h.start() for h in money_hits), default=len(line))
                description = line[:cut].rstrip()
                dated = DATED.match(description)
                if dated and abs(len(line) - len(line.lstrip()) - columns[0]) > 2:
                    raise ValueError("posting date outside printed date column")
                if dated and abs(len(line) - len(line.lstrip()) - columns[0]) <= 2:
                    finish()
                    if prefixed is not None:
                        if money_hits:
                            raise ValueError("duplicate numeric fragments for posting")
                        amount, balance = prefixed
                        prefixed = None
                    pending = SourceRow(_posting(dated[1], dated[2], source.start, source.end), _flat(dated[3]), amount, balance, pages[page_index].page)
                elif money_hits:
                    if balance is None:
                        raise ValueError("numeric fragment missing running balance")
                    if pending is not None and pending.balance is None:
                        pending.amount, pending.balance = amount, balance
                        if description.strip():
                            if len(description) - len(description.lstrip()) < columns[1] + 2:
                                raise ValueError("unparsed date in wrapped posting")
                            pending.description += ' ' + _flat(description)
                    elif not description.strip() and prefixed is None:
                        prefixed = (amount, balance)
                    else:
                        raise ValueError("orphan/duplicate numeric fragment")
                else:
                    if (pending is None or prefixed is not None or ended()
                            or len(line) - len(line.lstrip()) < columns[1] + 2
                            or len(line.rstrip()) >= columns[2] - 6):
                        raise ValueError("orphan/out-of-column wrapped description")
                    pending.description += ' ' + s
            if prefixed is not None:
                raise ValueError("orphan numeric fragment at physical page end")
            if mode == 'voucher':
                mode = 'ledger' if current else None
        finish()
        if not disclosure or len(started) != len(source.accounts):
            raise ValueError("missing account ledger or final disclosure section")
        for account in source.accounts:
            verify_account(account, source)


ADAPTERS = (NavyFederalAdapter(),)


def _result(source, account, pages, names, issue):
    valid = not issue
    start = account.opening_date if valid and account else source.start
    end = account.closing_date if valid and account else source.end
    anchor = source.start + (source.end - source.start) / 2 if source.start and source.end else None
    row = MonthResult(month=anchor.strftime('%Y-%m') if anchor else '',
        gross_deposits=account.credits / 100 if account else None,
        deposit_count=sum(r.amount is not None and r.amount > 0 for r in account.rows) if valid and account else None,
        negative_days=sum(x < 0 for x in account.balances.values()) if valid and account else None,
        negative_days_complete=valid, confidence=.98 if valid else .6,
        bank=source.bank, last4=re.sub(r'\D', '', account.account)[-4:] if account else '',
        holder_text_match=name_match(names, source.holder) if names else 'no',
        account_type='business' if account and re.search(r'\b(?:business|commercial)\b', account.product, re.I) else 'unclear',
        period_start=start.isoformat() if start else '', period_end=end.isoformat() if end else '',
        source_file=pages[0].file, financial_reconciled=valid, activity_verified=valid,
        beginning_balance=account.opening / 100 if account else None,
        ending_balance=account.closing / 100 if account else None,
        native_combined=len(source.accounts) > 1,
        notes=(["native source ledger: all physical pages, account inventories, summary cents, posted rows and every running balance verified",
                "negative days reconstructed only over dated account boundaries, including weekends; no account selected or combined"] if valid else
               ['review conflict: source ledger ' + issue]))
    row.native_terminal_conflict = not valid
    row.native_periods_complete = valid
    row.source_account_product = account.product if account else ''
    row.source_account_kind = ('savings' if account and re.search(r'savings|money\s+market', account.product, re.I) else 'checking' if account and re.search(r'checking', account.product, re.I) else 'unknown')
    row.source_account_closed = account.closed if account else False
    row.native_source_ledger_evidence = dict(adapter=source.adapter, complete=valid,
        source_period_start=source.start.isoformat() if source.start else '',
        source_period_end=source.end.isoformat() if source.end else '',
        coverage_start=start.isoformat() if valid and start else '', coverage_end=end.isoformat() if valid and end else '',
        physical_pages=source.physical_pages, physical_page_count=len(source.physical_pages),
        account_inventory_count=len(source.accounts), account_kind=row.source_account_kind,
        product=row.source_account_product, account_closed=row.source_account_closed,
        account_key=hashlib.sha256(account.account.encode()).hexdigest() if account else '',
        opening_cents=account.opening if account else None, credits_cents=account.credits if account else None,
        debits_cents=account.debits if account else None, closing_cents=account.closing if account else None,
        posted_row_count=len(account.rows) - 2 if valid and account else None,
        ledger_pages=account.ledger_pages if account else [],
        running_balance_count=len(account.rows) if valid and account else None,
        actual_account_days=len(account.balances) if valid and account else None,
        daily_balances_cents={d.isoformat(): v for d, v in account.balances.items()} if valid and account else {},
        posted_rows=[dict(date=r.date.isoformat(), amount_cents=r.amount, balance_cents=r.balance, page=r.page)
                     for r in account.rows[1:-1]] if valid and account else [])
    return row


def read_source_ledger_file(pages, name_candidates):
    """None for unrelated input; otherwise complete account results or terminal conflicts.

    Pass every PageText from one physical file in source order. Native positioned
    text is required. Concatenated complete statement cycles are supported, but
    missing, repeated, interleaved or reordered physical pages are never repaired.
    """
    if not pages:
        return None
    texts = [p.layout or p.text for p in pages]
    adapters = [a for a in ADAPTERS if a.recognizes(texts)]
    if not adapters:
        return None
    sources = []
    issue = ''
    try:
        if len(adapters) != 1:
            raise ValueError("ambiguous source adapter")
        cursor = 0
        while cursor < len(pages):
            source = SourceStatement()
            sources.append(source)
            declaration = PAGE.findall(texts[cursor])
            if len(declaration) != 1 or declaration[0][0] != '1':
                # Recover only a cover's explicit inventory, never row facts.
                adapters[0].summary(texts[cursor], source)
                raise ValueError("missing/reordered cycle cover page")
            count = int(declaration[0][1])
            if count < 1 or count > len(pages) - cursor:
                adapters[0].summary(texts[cursor], source)
                raise ValueError("incomplete declared physical page count")
            adapters[0].read_cycle(pages[cursor:cursor + count], texts[cursor:cursor + count], source)
            cursor += count
        if [p.page for p in pages] != list(range(1, len(pages) + 1)) or len({p.file for p in pages}) != 1:
            raise ValueError("incomplete/duplicate/reordered physical source pages")
        if any(p.ocr or not p.layout for p in pages):
            raise ValueError("native positioned source pages unavailable")
        identities = [(s.start, s.end, a.account) for s in sources for a in s.accounts]
        if len(set(identities)) != len(identities):
            raise ValueError("duplicate source account/period")
    except (ValueError, IndexError, KeyError, TypeError, ArithmeticError) as exc:
        issue = str(exc) or 'unproved source ledger'
    if not sources:
        sources = [SourceStatement()]
    return [_result(source, account, pages, name_candidates, issue)
            for source in sources for account in (source.accounts or [None])]
