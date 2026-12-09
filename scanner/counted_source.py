"""Native single-account counted-source reader. No I/O or provider dependencies.

None means unrelated; recognized but unproved sources return terminal MonthResult
rows. Every physical page, posting occurrence, count and cent must be accounted for.
This deliberately narrow grammar does not infer missing pages, dates or signs.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from collections import defaultdict
from decimal import Decimal

from .rules import MonthResult, name_match

NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"
MONEY = rf"(?:-?\$?{NUM}|\$?{NUM}-|\(\$?{NUM}\))"
SHORT = r"\d{1,2}/\d{1,2}"
FULL = SHORT + r"/(?:\d{4}|\d{2})"
MONTHS = {name.casefold(): i for i, name in enumerate(calendar.month_name) if name}
LONG = r"(?:" + "|".join(calendar.month_name[1:]) + r")\s+\d{1,2},\s+\d{4}"
ACCOUNT = r"[\dXx*][\dXx* ]{2,}[\dXx*]"
SECTIONS = ('Deposits and other credits', 'Withdrawals and other debits',
            'Service fees', 'Daily ledger balances')
SECTION = re.compile(r"^(" + "|".join(SECTIONS) + r")(\s*-\s*continued)?$", re.I)
PAIR = re.compile(rf"({SHORT})\s+({MONEY})(?=\s|$)")
ACCOUNT_HEADER = re.compile(
    r"\b(?:Account|Acct\.?)\s*(?:number|no\.?|#|ending(?:\s+in)?)\s*:?\s*[Xx*\d][Xx*\d ]{2,}", re.I)


def _flat(value):
    return ' '.join(value.split())


def _cents(value):
    if not re.fullmatch(MONEY, value):
        raise ValueError('malformed signed cents')
    negative = value.startswith(('-', '(')) or value.endswith('-')
    return (-1 if negative else 1) * int(Decimal(re.sub(r'[^\d.]', '', value)) * 100)


def _long_date(value):
    month, day, year = _flat(value).replace(',', '').split()
    return dt.date(int(year), MONTHS[month.casefold()], int(day))


def _posting_date(value, data):
    bits = list(map(int, value.split('/')))
    if len(bits) == 3:
        month, day, year = bits
        date = dt.date(year + 2000 if year < 100 else year, month, day)
    else:
        month, day = bits
        date = dt.date(data['start'].year, month, day)
    if not data['start'] <= date <= data['end']:
        raise ValueError('posting/balance date outside printed period')
    return date


def _account(value):
    return re.sub(r'\s', '', value).upper()


def _recognized(texts):
    text = '\n'.join(texts)
    # A daily-table label alone is shared by unrelated uncounted printers.
    # Keep the complete positioned identity as a second family signature so
    # removing both count labels from a counted source cannot enable fallback.
    positioned_identity = re.search(
        rf'for\s+{LONG}\s+to\s+{LONG}\s+Account\s+number:\s*{ACCOUNT}', text, re.I)
    return bool(re.search(r'#\s*of\s+(?:deposits/credits|withdrawals/debits)', text, re.I)
                or (positioned_identity and re.search(r'Daily\s+ledger\s+balances', text, re.I)
                    and re.search(r'Deposits\s+and\s+other\s+credits', text, re.I)))


def _not_posting(line):
    """Narrative is never an escape hatch for a dated or amount-column row."""
    s = _flat(line)
    if re.match(r'^\d{1,2}/\d{1,2}(?:/|\s|$)', s) or re.search(rf'{MONEY}\s*$', s):
        raise ValueError('unclassified dated/amount row outside posting table')
    if ACCOUNT_HEADER.search(s) or re.search(r'\bAccount\s+summary\b', s, re.I):
        raise ValueError('unclassified account identity or summary')


def _summary(lines, data):
    flat = [_flat(line) for line in lines]
    hits = [i for i, s in enumerate(flat) if s.casefold() == 'account summary']
    if len(hits) != 1:
        raise ValueError('missing/duplicate first-page account summary')
    pos = hits[0]
    if pos < 3:
        raise ValueError('missing positioned account title/product')
    identity = re.fullmatch(rf'for\s+({LONG})\s+to\s+({LONG})\s+Account\s+number:\s*({ACCOUNT})', flat[pos-2], re.I)
    if not identity:
        raise ValueError('unproved first-page account/period binding')
    data.update(start=_long_date(identity[1]), end=_long_date(identity[2]),
                account=_account(identity[3]), holder=flat[pos-1], product=flat[pos-3])
    if not data['product'].startswith('Your ') or not data['holder']:
        raise ValueError('unproved positioned account product/title')
    _not_posting(lines[pos-3])
    _not_posting(lines[pos-1])
    if len(re.sub(r'\D', '', data['account'])) < 4:
        raise ValueError('insufficient account identity')
    # Only complete calendar months are certified by this reader.
    start, end = data['start'], data['end']
    if start.day != 1 or (start.year, start.month) != (end.year, end.month) or end.day != calendar.monthrange(end.year, end.month)[1]:
        raise ValueError('printed period is not one complete calendar month')
    bank = [s for s in flat[:pos-3] if re.fullmatch(r'.*\bBank\b.*', s, re.I)]
    if len(bank) != 1:
        raise ValueError('ambiguous/missing positioned institution name')
    data['bank'] = bank[0]
    patterns = (
        ('opening', rf'Beginning balance on ({LONG}) ({MONEY})'),
        ('credit_count', r'# of deposits/credits: (\d+)'),
        ('credits', rf'Deposits and other credits ({MONEY})'),
        ('debit_count', r'# of withdrawals/debits: (\d+)'),
        ('debits', rf'Withdrawals and other debits ({MONEY})'),
        ('previous_items', r'# of items-previous cycle[¹1]?: (\d+)'),
        ('checks', rf'Checks ({MONEY})'),
        ('days', r'# of days in cycle: (\d+)'),
        ('fees', rf'Service fees ({MONEY})'),
        ('average', rf'Average ledger balance: ({MONEY})'),
        ('closing', rf'Ending balance on ({LONG}) ({MONEY})'),
    )
    for offset, (key, pattern) in enumerate(patterns, pos+1):
        hit = re.fullmatch(pattern, flat[offset], re.I)
        if not hit:
            raise ValueError('missing/malformed/reordered summary ' + key)
        if key in ('opening', 'closing'):
            if _long_date(hit[1]) != data['start' if key == 'opening' else 'end']:
                raise ValueError('summary balance date differs from bound period')
            data[key] = _cents(hit[2])
        elif key in ('credit_count', 'debit_count', 'days', 'previous_items'):
            data[key] = int(hit[1])
        else:
            data[key] = _cents(hit[1])
    if data['days'] != (end-start).days+1:
        raise ValueError('printed day count mismatch')
    if data['credits'] < 0 or data['debits'] > 0 or data['fees'] > 0:
        raise ValueError('summary section sign conflict')
    if data['checks'] != 0:
        raise ValueError('nonzero separate checks require an unsupported posting grammar')
    if data['opening'] + data['credits'] + data['debits'] + data['fees'] != data['closing']:
        raise ValueError('summary cent equation mismatch')
    # No other account identity, statement cycle, or summary may hide in advertising.
    for line in lines[:pos-3] + lines[pos+12:]:
        _not_posting(line)
    return pos-2


def _read(pages, texts, data):
    if len({p.file for p in pages}) != 1 or [p.page for p in pages] != list(range(1, len(pages)+1)):
        raise ValueError('missing/duplicate/reordered physical page inventory')
    if any(p.ocr or not p.layout for p in pages):
        raise ValueError('native positioned physical page unavailable')
    bodies = []
    for number, text in enumerate(texts, 1):
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        matches = re.findall(r'\bPage\s+(\d+)\s+of\s+(\d+)\b', text, re.I)
        if matches != [(str(number), str(len(pages)))]:
            raise ValueError('printed Page i of N inventory mismatch')
        footer = rf'Page {number} of {len(pages)}'
        if number == 1:
            footer = r'(?:PULL: [A-Z] CYCLE: \d+ SPEC: [A-Z] DELIVERY: [A-Z] TYPE: (?:[A-Z] )?IMAGE: [A-Z] BC: [A-Z]{2} )?' + footer
        if not re.fullmatch(footer, _flat(lines[-1]), re.I):
            raise ValueError('page inventory footer not in native footer position')
        bodies.append(lines[:-1])
    first = bodies[0]
    first_identity = _summary(first, data)
    # Exactly one main account identity per physical page. Card subsections are
    # explicitly typed, masked subordinate instruments, never extra bank accounts.
    for i, lines in enumerate(bodies):
        account_rows = []
        for j, line in enumerate(lines):
            s = _flat(line)
            if ACCOUNT_HEADER.search(s):
                if re.fullmatch(rf'(?:Subtotal for card account #|Card account #) [Xx* ]+\d{{4}}(?: {MONEY})?', s, re.I):
                    continue
                account_rows.append(j)
        if i == 0:
            if account_rows != [first_identity]:
                raise ValueError('extra/missing first-page account identity')
            continue
        if len(account_rows) != 1 or account_rows[0] > 1:
            raise ValueError('extra/missing continuation account identity')
        j = account_rows[0]
        hit = re.fullmatch(rf'(.+?)\s*!\s*Account\s*#\s*({ACCOUNT})\s*!\s*({LONG})\s+to\s+({LONG})', _flat(lines[j]), re.I)
        if not hit or (_flat(hit[1]), _account(hit[2]), _long_date(hit[3]), _long_date(hit[4])) != (data['holder'], data['account'], data['start'], data['end']):
            raise ValueError('continuation account/title/period binding conflict')
        if j and _flat(lines[0]).casefold() != 'your checking account':
            raise ValueError('unclassified continuation page header')
        bodies[i] = lines[j+1:]
    joined = '\n'.join(texts)
    cycles = re.findall(rf'({LONG})\s+to\s+({LONG})', joined, re.I)
    if len(cycles) != len(pages) or any((_long_date(a), _long_date(b)) != (data['start'], data['end']) for a, b in cycles):
        raise ValueError('extra/missing/conflicting printed period identities')
    if len(re.findall(r'\bAccount\s+summary\b', joined, re.I)) != 1:
        raise ValueError('extra account summary')
    if len(re.findall(r'#\s*of\s+deposits/credits', joined, re.I)) != 1 or len(re.findall(r'#\s*of\s+withdrawals/debits', joined, re.I)) != 1:
        raise ValueError('extra/missing printed posting counts')

    postings = [[], [], []]
    printed = {}
    completed = set()
    rank, active, headers, pending, carry = -1, None, None, None, False
    card = None
    card_net = 0
    continued = False

    def finish():
        nonlocal pending
        if pending is not None:
            section, date, amount, description, page_number, line_number = pending
            postings[section].append((date, amount, description, page_number, line_number))
            pending = None

    def finish_card():
        if card is not None:
            raise ValueError('missing printed card subtotal')

    for i, lines in enumerate(bodies[1:], 2):
        # A non-financial page still needs bound account/period and numbered footer.
        if len(lines) == 1 and _flat(lines[0]).casefold() == 'this page intentionally left blank':
            if carry:
                raise ValueError('blank page interrupts continued financial section')
            continue
        if i == 2 and lines and _flat(lines[0]).casefold() == 'important information:':
            if not any(_flat(s).casefold() == 'bank deposit accounts' for s in lines):
                raise ValueError('unclassified disclosure page')
            for line in lines:
                _not_posting(line)
                if SECTION.fullmatch(_flat(line)):
                    raise ValueError('financial section on disclosure page')
            continue
        local_section, continued = False, False
        headers = None
        for j, line in enumerate(lines, 1):
            s = _flat(line)
            heading = SECTION.fullmatch(s)
            if heading:
                new_rank = next(k for k, name in enumerate(SECTIONS) if name.casefold() == heading[1].casefold())
                is_cont = bool(heading[2])
                if is_cont:
                    if local_section or not carry or new_rank != rank or new_rank in completed:
                        raise ValueError('unproved/duplicate continued section')
                else:
                    finish()
                    if carry or new_rank != rank+1 or (rank in (0, 1) and rank not in completed):
                        raise ValueError('missing/reordered/duplicate financial section')
                    finish_card()
                rank = active = new_rank
                headers, local_section, carry = None, True, False
                continue
            if s.casefold() == 'continued on the next page':
                if not local_section or active in completed or continued:
                    raise ValueError('orphan/duplicate continuation marker')
                continued = carry = True
                headers = None
                continue
            if continued:
                _not_posting(line)
                if re.search(r'\b(?:Total|Date|Amount|Checks)\b', s, re.I):
                    raise ValueError('unparsed financial content after continuation marker')
                continue
            if not local_section:
                raise ValueError('unclassified physical page/body content')
            if active == 3:
                if re.fullmatch(r'(?:Date Balance\s*\(\$\)\s*)+', s, re.I):
                    if headers is not None:
                        raise ValueError('duplicate daily balance columns')
                    headers = True
                    continue
                hits = list(PAIR.finditer(line))
                if not headers or not hits or PAIR.sub('', line).strip():
                    raise ValueError('unparsed/partial daily ledger row')
                for hit in hits:
                    date = _posting_date(hit[1], data)
                    if date in printed:
                        raise ValueError('duplicate printed daily ledger date')
                    printed[date] = _cents(hit[2])
                continue
            total = re.fullmatch(rf'Total {SECTIONS[active]} ({MONEY})', s, re.I)
            if total:
                finish()
                finish_card()
                if active in completed or (headers is None and active != 2):
                    raise ValueError('duplicate/missing table total or columns')
                if _cents(total[1]) != data[('credits', 'debits', 'fees')[active]]:
                    raise ValueError('printed section total differs from summary')
                completed.add(active)
                headers = None
                continue
            if re.fullmatch(r'Date (?:Description|Transaction description) Amount', s, re.I):
                if headers is not None or active in completed:
                    raise ValueError('duplicate/misplaced transaction columns')
                desc_column = line.index('Transaction') if 'Transaction' in line else line.index('Description')
                headers = (line.index('Date'), desc_column, line.rfind('Amount')+6)
                continue
            card_head = re.fullmatch(r'Card account # ([Xx* ]+\d{4})', s, re.I)
            card_total = re.fullmatch(rf'Subtotal for card account # ([Xx* ]+\d{{4}}) ({MONEY})', s, re.I)
            if card_head or card_total:
                finish()
                if active != 1 or headers is None:
                    raise ValueError('card subsection outside debit table')
                if card_head:
                    finish_card()
                    card, card_net = _account(card_head[1]), 0
                else:
                    if card != _account(card_total[1]) or card_net != _cents(card_total[2]):
                        raise ValueError('card subtotal account/cents mismatch')
                    card, card_net = None, 0
                continue
            dated = re.match(rf'^\s*({FULL})(?=\s|$)', line)
            if dated:
                finish()
                hit = re.fullmatch(rf'\s*({FULL})\s+(.+?)\s+({MONEY})\s*', line)
                if headers is None or not hit or active in completed:
                    raise ValueError('unparseable/misplaced dated posting occurrence')
                left, desc, edge = headers
                if abs(dated.start(1)-left) > 4 or abs(len(line)-edge) > 3:
                    raise ValueError('posting outside native date/amount columns')
                amount = _cents(hit[3])
                if (active == 0 and amount <= 0) or (active in (1, 2) and amount >= 0):
                    raise ValueError('posting sign conflicts with printed section')
                date = _posting_date(hit[1], data)
                pending = [active, date, amount, _flat(hit[2]), i, j]
                if card is not None:
                    card_net += amount
                continue
            if headers is not None:
                # Descriptions can wrap, but neither a new malformed date nor an
                # amount in the amount column may be silently folded into prose.
                if (pending is None or len(line)-len(line.lstrip()) < headers[1]-3
                        or len(line) >= headers[2]-4
                        or re.match(r'^\d{1,2}/', s)):
                    raise ValueError('orphan/unparseable posting description/amount row')
                pending[3] += ' ' + s
                continue
            if active == 2:
                # Fee disclosure prose precedes its independent dated posting
                # table; zero fees may have prose only and no table/total.
                if re.fullmatch(rf'Total (?:Overdraft fees|NSF: Returned Item fees) {MONEY} {MONEY}(?: and/or NSF: Returned Items)?', s, re.I):
                    continue
                _not_posting(line)
                if re.match(r'^(?:Date\b|Total service fees\b|Checks\b|Beginning balance\b|Ending balance\b)', s, re.I):
                    raise ValueError('unparsed fee financial row')
                # Disclosure tables have two monetary columns and may share a
                # line with refund narrative; they are never dated postings.
                continue
            raise ValueError('unclassified financial content')
        if not carry:
            finish()
        if not local_section:
            raise ValueError('unclassified physical page')
        if not carry and active == 2 and 2 not in completed:
            raise ValueError('fee narrative/table lacks continuation or daily ledger boundary')
        if not carry and active in (0, 1) and active not in completed:
            raise ValueError('unterminated posting table without continuation')
    finish()
    finish_card()
    if carry or rank != 3 or not {0, 1}.issubset(completed):
        raise ValueError('missing/unterminated transaction or daily ledger section')
    if postings[2] and 2 not in completed:
        raise ValueError('fee postings lack independent printed total')
    if data['fees'] and not postings[2]:
        raise ValueError('nonzero service fees lack dated postings')
    if (len(postings[0]), sum(row[1] for row in postings[0])) != (data['credit_count'], data['credits']):
        raise ValueError('every credit occurrence count/cents mismatch')
    if len(postings[1])+len(postings[2]) != data['debit_count']:
        raise ValueError('every debit occurrence count (including service fees) mismatch')
    if sum(row[1] for row in postings[1]) != data['debits'] or sum(row[1] for row in postings[2]) != data['fees']:
        raise ValueError('complete debit/fee posting cents mismatch')
    net = defaultdict(int)
    for section in postings:
        for date, amount, *_ in section:
            net[date] += amount
    balances, running = {}, data['opening']
    for offset in range(data['days']):
        date = data['start'] + dt.timedelta(days=offset)
        running += net.get(date, 0)
        balances[date] = running
    if running != data['closing']:
        raise ValueError('independent complete ledger closing cents mismatch')
    if not printed or not set(net).issubset(printed) or data['start'] not in printed:
        raise ValueError('printed daily ledger lacks opening/posting-date corroboration')
    if any(balances[date] != amount for date, amount in printed.items()):
        raise ValueError('printed daily ledger differs from complete posting ledger')
    if printed[max(printed)] != data['closing']:
        raise ValueError('last printed daily ledger does not corroborate closing')
    data.update(postings=postings, balances=balances, printed=printed)


def read_counted_source_file(pages, name_candidates):
    """Return None if unrelated, otherwise terminal list[MonthResult]."""
    if not pages:
        return None
    texts = [p.layout or p.text for p in pages]
    if not _recognized(texts):
        return None
    data = dict(bank='', holder='', account='', product='')
    issues = []
    try:
        _read(pages, texts, data)
    except (ValueError, IndexError, KeyError, ArithmeticError, AttributeError, TypeError) as exc:
        issues.append(str(exc) or 'unproved counted source')
    valid = not issues
    start, end = data.get('start'), data.get('end')
    row = MonthResult(month=start.strftime('%Y-%m') if start else '',
        gross_deposits=data['credits']/100 if 'credits' in data else None,
        deposit_count=data.get('credit_count'),
        negative_days=sum(value < 0 for value in data['balances'].values()) if valid else None,
        negative_days_complete=valid, confidence=.95 if valid else .6,
        bank=data['bank'], last4=re.sub(r'\D', '', data['account'])[-4:],
        holder_text_match=name_match(name_candidates, data['holder']) if name_candidates else 'no',
        account_type='business' if re.search(r'\b(?:business|commercial)\b', data['product'], re.I) else 'unclear',
        notes=([
            'native counted-source complete physical Page i of N inventory and exact single-account/calendar-period binding proved',
            'every native dated posting occurrence counted without deduplication; debit count includes independently posted service fees',
            'printed section totals and opening plus signed net equal closing in exact integer cents',
            'independent full posting ledger reconstructs each actual calendar day and matches every printed daily ledger entry'
        ] if valid else ['review conflict: native counted-source ' + issue for issue in issues]),
        period_start=start.isoformat() if start else '', period_end=end.isoformat() if end else '',
        source_file=getattr(pages[0], 'file', ''), financial_reconciled=valid, activity_verified=valid,
        beginning_balance=data['opening']/100 if 'opening' in data else None,
        ending_balance=data['closing']/100 if 'closing' in data else None)
    row.native_terminal_conflict = not valid
    row.native_counted_source_evidence = {
        'physical_pages': len(pages), 'source_verified': valid,
        'credit_count': data.get('credit_count'), 'debit_count': data.get('debit_count'),
        'credits_cents': data.get('credits'), 'debits_cents': data.get('debits'), 'fees_cents': data.get('fees'),
        'posting_counts': [len(section) for section in data['postings']] if valid else None,
        'printed_balance_count': len(data.get('printed', {})),
        'actual_calendar_days': len(data.get('balances', {})),
    }
    return [row]
