"""Fail-closed native Category/ALL ACTIVITY proof; no bank/customer allowlists.

The checks/deposits before ALL ACTIVITY and image annexes are duplicate evidence,
not postings. Only exhaustive activity with counts, cents, page continuity and
independent daily corroboration can establish nonposting calendar balances.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from decimal import Decimal

from .rules import MonthResult, name_match

DATE = r"\d{2}/\d{2}/(?:\d{4}|\d{2})"
NUMBER = r"(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}"
AMOUNT = rf"(?:\$?{NUMBER}[ \t]*[-+]|\(\$?{NUMBER}\)|-?\$?{NUMBER})"
CREDIT = {"deposits", "automatic deposits", "miscellaneous credits"}
DEBIT = {"debits", "automatic teller withdrawals", "automatic withdrawals", "card activity"}
HEADER = re.compile(rf"(?:Statement|Stmt\.)\s*Date\s*:\s*({DATE})", re.I)
ACCOUNT = re.compile(r"Account\s+No\.\s*:\s*([Xx*\d]+)", re.I)
FOOTER = re.compile(r"(Continued|End\s+Statement)\s+(\d+)/(\d+)/(\d+)(E)?\s*$", re.I)


def _flat(text):
    return " ".join(text.split())


def _date(text):
    m, d, y = map(int, text.split('/'))
    return dt.date(y + 2000 if y < 100 else y, m, d)


def _cents(text):
    text = re.sub(r"\s+", "", text)
    if not re.fullmatch(AMOUNT, text):
        raise ValueError("malformed money")
    sign = -1 if text.startswith(('-', '(')) or text.endswith('-') else 1
    return sign * int(Decimal(re.sub(r"[^\d.]", "", text)) * 100)


def _summary(first, data):
    heads = list(re.finditer(r"^\s*Category\s+Number\s+Amount\s*$", first, re.M | re.I))
    if len(heads) != 1:
        raise ValueError("missing or duplicate category summary")
    values = {}
    boundaries = {}
    for line in first[heads[0].end():].splitlines():
        s = _flat(line)
        if not s:
            continue
        b = re.fullmatch(rf"(Balance Forward From|Ending Balance On) ({DATE}) ({AMOUNT})", s, re.I)
        if b:
            key = 'opening' if b[1].lower().startswith('balance') else 'closing'
            if key in boundaries:
                raise ValueError("duplicate summary boundary")
            boundaries[key] = (_date(b[2]), _cents(b[3]))
            if key == 'closing':
                break
            continue
        m = re.fullmatch(rf"([A-Za-z ]+?) (\d+) ({AMOUNT})", s)
        if not m or m[1].lower() not in CREDIT | DEBIT or m[1].lower() in values:
            raise ValueError("unknown, duplicate or malformed category row")
        label, count, amount = m[1].lower(), int(m[2]), _cents(m[3])
        if amount < 0 or (count == 0 and amount != 0):
            raise ValueError("invalid category count/money")
        values[label] = (count, amount)
    if set(boundaries) != {'opening', 'closing'} or not CREDIT & values.keys() or not DEBIT & values.keys():
        raise ValueError("missing summary boundary or flow category")
    start = boundaries['opening'][0] + dt.timedelta(days=1)
    end = boundaries['closing'][0]
    if not 20 <= (end-start).days+1 <= 35 or end != data['end']:
        raise ValueError("summary dates differ from actual statement header")
    data.update(start=start, opening=boundaries['opening'][1], closing=boundaries['closing'][1], categories=values)
    for kind, labels in [('credit', CREDIT), ('debit', DEBIT)]:
        data[kind+'_count'] = sum(v[0] for k, v in values.items() if k in labels)
        data[kind+'_cents'] = sum(v[1] for k, v in values.items() if k in labels)
    if data['opening'] + data['credit_cents'] - data['debit_cents'] != data['closing']:
        raise ValueError("summary signed opening/credit/debit/closing cent mismatch")


def _activity(pages, data):
    issues, tx, printed = data['issues'], [], {}
    sections, cycle_days, beginnings = [], [], []
    check_numbers = set()
    for p in pages:
        active, mode, edge, date_edge = None, None, None, None
        # Explicit image annexes have their own identity/header/footer checks.
        if re.search(r"^\s*IMAGE\s+STATEMENT\s*$", p.layout, re.M | re.I):
            if re.search(r"^\s*(?:ALL\s+(?:CREDIT|DEBIT)\s+ACTIVITY|DAILY\s+BALANCE\s+SUMMARY)", p.layout, re.M | re.I):
                issues.append('activity unexpectedly embedded in image annex')
            continue
        for line in p.layout.splitlines():
            s = _flat(line)
            title = re.fullmatch(r"(ALL (DEBIT|CREDIT) ACTIVITY|DAILY BALANCE SUMMARY)( \(cont\.\))?", s, re.I)
            if title:
                active = title[2].lower() if title[2] else 'daily'
                if title[3]:
                    if not sections or sections[-1] != active:
                        issues.append('orphan or conflicting activity continuation')
                else:
                    sections.append(active)
                mode, edge = None, None
                continue
            cycle = re.fullmatch(r"This Statement Cycle Reflects (\d+) Days", s, re.I)
            if cycle:
                cycle_days.append(int(cycle[1]))
                active = None
                continue
            if not active:
                continue
            if FOOTER.fullmatch(s):
                active = None
                continue
            begin = re.fullmatch(rf"Beginning Ledger Balance on ({DATE}) was ({AMOUNT})", s, re.I)
            if begin:
                beginnings.append((_date(begin[1]), _cents(begin[2])))
                continue
            if re.fullmatch(r"(?:Date (?:Check #|Type|Balance) (?:Amount )?)+", s+' ', re.I):
                # Repeated compact columns. Every dated cell must be consumed.
                mode = 'daily' if active == 'daily' else ('check' if 'Check' in s else 'deposit')
                edge = None
                continue
            if re.fullmatch(r"Date Description Amount", s, re.I):
                mode = 'description'
                edge = re.search(r"Amount\s*$", line, re.I).end()
                date_edge = re.search(r"Date", line, re.I).end()
                continue
            if not s:
                continue
            try:
                if mode in ('check', 'deposit', 'daily'):
                    middle = r"(?:\d+\*?|Withdraw)" if mode == 'check' else ('Deposit' if mode == 'deposit' else '')
                    pattern = rf"({DATE})\s+" + (middle+r"\s+" if middle else '') + rf"({AMOUNT})(?=\s|$)"
                    hits = list(re.finditer(pattern, line, re.I))
                    if not hits or re.sub(pattern, '', line, flags=re.I).strip():
                        raise ValueError('malformed compact activity/daily row')
                    for hit in hits:
                        d, amount = _date(hit[1]), _cents(hit[2])
                        if mode == 'daily':
                            if d in printed:
                                raise ValueError('duplicate printed daily date')
                            printed[d] = amount
                        else:
                            if (mode == 'check' and active != 'debit') or (mode == 'deposit' and active != 'credit'):
                                raise ValueError('compact column conflicts with activity direction')
                            if mode == 'check':
                                serial = hit[0].split()[1].rstrip('*')
                                if serial.lower() != 'withdraw':
                                    if serial in check_numbers:
                                        raise ValueError('duplicate check number in exhaustive debit activity')
                                    check_numbers.add(serial)
                            tx.append((d, amount, active, mode))
                elif mode == 'description':
                    m = re.fullmatch(rf"\s*({DATE})\s+.+?\s+({AMOUNT})\s*", line)
                    if m:
                        amount_end = len(line.rstrip())
                        if abs(amount_end-edge) > 2 or m.start(1) > date_edge+2:
                            raise ValueError('activity date/money outside positioned posting columns')
                        tx.append((_date(m[1]), _cents(m[2]), active, 'description'))
                    elif re.match(rf"^\s*{DATE}\b", line) or re.search(rf"({AMOUNT})\s*$", line):
                        raise ValueError('malformed dated/undated activity amount')
                    # A wrapped, nonnumeric description is not an extra posting.
                else:
                    raise ValueError('activity missing supported positioned column header')
            except ValueError as exc:
                issues.append(str(exc))
    if sections != ['debit', 'credit', 'daily']:
        issues.append('missing, duplicate or reordered exhaustive activity sections')
    if cycle_days != [(data['end']-data['start']).days+1]:
        issues.append('printed cycle length missing or inconsistent')
    if beginnings != [(data['start']-dt.timedelta(days=1), data['opening'])]:
        issues.append('daily opening date/signed balance differs from summary')
    for kind in ('credit', 'debit'):
        rows = [t for t in tx if t[2] == kind]
        if (len(rows), sum(t[1] for t in rows)) != (data[kind+'_count'], data[kind+'_cents']):
            issues.append(kind+' ledger count/cent total differs from category summary')
    for mode, label in [('check', 'debits'), ('deposit', 'deposits')]:
        rows = [t for t in tx if t[3] == mode]
        if (len(rows), sum(t[1] for t in rows)) != data['categories'].get(label, (0, 0)):
            issues.append(mode+' compact category count/cent mismatch')
    net = defaultdict(int)
    for d, amount, kind, _ in tx:
        if amount < 0 or not data['start'] <= d <= data['end']:
            issues.append('negative activity amount or posting date outside actual cycle')
        net[d] += amount if kind == 'credit' else -amount
    run, calendar_balances = data['opening'], {}
    for offset in range((data['end']-data['start']).days+1):
        d = data['start']+dt.timedelta(days=offset)
        run += net.get(d, 0)
        calendar_balances[d] = run
    if run != data['closing']:
        issues.append('reconstructed signed closing differs to the cent')
    if not printed or set(net) != set(printed) or any(calendar_balances.get(d) != a for d, a in printed.items()):
        issues.append('complete posting EOD and every printed daily date/balance differ')
    data.update(tx=tx, daily=printed, calendar=calendar_balances)


def read_category_activity_file(pages, names):
    """None: unrelated format. Recognized malformed files return unverified facts.

    Native positioned rows and complete physical page sequence are mandatory.
    One actual cycle/account per file; mixed cycles fail closed, never cherry-pick.
    """
    if not pages:
        return None
    first = pages[0].layout or pages[0].text
    whole = '\n'.join(p.layout or p.text for p in pages)
    if not ((re.search(r"Category\s+Number\s+Amount", first, re.I)
             and re.search(r"ACCOUNTS\s+AT\s+A\s+GLANCE", first, re.I))
            or (HEADER.search(first) and re.search(r"ALL\s+(?:DEBIT|CREDIT)\s+ACTIVITY", whole, re.I)
                and FOOTER.search(first))):
        return None
    h = HEADER.search(first)
    if not h:
        return [MonthResult(month='', gross_deposits=None, financial_reconciled=False,
                            source_file=pages[0].file, notes=['review conflict: missing native category statement header'])]
    issues = []
    try:
        end = _date(h[1])
    except ValueError:
        return [MonthResult(month='', gross_deposits=None, financial_reconciled=False,
                            source_file=pages[0].file, notes=['review conflict: invalid native category ending date'])]
    data = dict(end=end, issues=issues)
    account = ACCOUNT.search(first)
    account = account[1] if account else ''
    if len(re.sub(r'\D', '', account)) < 4:
        issues.append('missing native account identity')
    sequence = None
    for index, p in enumerate(pages, 1):
        text = p.layout
        ph, pa, footer = HEADER.search(text), ACCOUNT.search(text), FOOTER.search(text)
        if p.ocr or not text or p.page != index or p.file != pages[0].file:
            issues.append('incomplete positioned native physical page sequence')
        if len(HEADER.findall(text)) != 1 or len(ACCOUNT.findall(text)) != 1:
            issues.append('duplicate or missing page identity')
        if not ph or ph[1] != h[1] or not pa or pa[1] != account:
            issues.append('page statement date/account mismatch')
        pn = re.search(r'\bPage\s*:\s*(\d+)', text, re.I)
        if not pn or int(pn[1]) != index or not footer:
            issues.append('missing native page number/footer')
        else:
            signature = (int(footer[2]), footer[3])
            if sequence is None:
                sequence = signature
            if signature != sequence or int(footer[2]) != len(pages) or int(footer[4]) != index:
                issues.append('page footer sequence/count mismatch')
            if bool(footer[5]) != (index == len(pages)) or (index == len(pages)) != bool(re.match('End', footer[1], re.I)):
                issues.append('missing/conflicting statement terminator')
    try:
        _summary(first, data)
        _activity(pages, data)
    except (ValueError, KeyError, IndexError, ArithmeticError) as exc:
        issues.append('malformed category activity: '+str(exc))
    head = first[:h.start()]
    bank = next((_flat(line) for line in head.splitlines() if re.search(r'\b(?:BANK|CREDIT UNION)\b', _flat(line), re.I)), '')
    product = re.search(r'^\s*(.+?)\s+SUMMARY\s*$', first, re.M | re.I)
    product = _flat(product[1]) if product else ''
    overview = re.search(r'^\s*'+re.escape(account)+r'\s+(.+?)\s+Deposit\s+('+AMOUNT+r')\s*$', first, re.M | re.I) if account else None
    overview_rows = re.findall(r'^\s*[Xx*\d]+\s+.+?\s+Deposit\s+'+AMOUNT+r'\s*$', first, re.M | re.I)
    if (not bank or not product or not overview or _flat(overview[1]) != product
            or len(overview_rows) != 1 or 'closing' not in data or _cents(overview[2]) != data['closing']):
        issues.append('actual account overview/product/signed closing mismatch')
    # Apostrophes join letters, rather than splitting possessives into fake words.
    # Only the mailing title is supplied, never activity counterparties or images.
    title = re.split(r'Tel\s*:', head, flags=re.I)[-1]
    title = '\n'.join(title.splitlines()[1:]) if re.search(r'Tel\s*:', head, re.I) else head
    apostrophes = str.maketrans('', '', "'’‘ʼ")
    match = name_match([n.translate(apostrophes) for n in names], title.translate(apostrophes)) if names else 'no'
    complete = not issues
    notes = [
        'native category full activity counts/credits/debits/checks/deposits reconcile to the cent',
        'every printed EOD matches exhaustive ledger; verified nonposting dates carried only within actual cycle',
        f"verified {len(data['tx'])} postings: {data['credit_count']} credits, {data['debit_count']} debits; "
        f"{len(data['daily'])} printed EOD dates; {len(data['calendar'])} actual cycle calendar dates",
    ] if complete else ['review conflict: native category activity '+s for s in dict.fromkeys(issues)]
    return [MonthResult(month=end.strftime('%Y-%m'), gross_deposits=data['credit_cents']/100 if 'credit_cents' in data else None,
        deposit_count=data.get('credit_count') if complete else None,
        negative_days=sum(a < 0 for a in data['calendar'].values()) if complete else None,
        negative_days_complete=complete, confidence=.99 if complete else .75,
        bank=bank, last4=re.sub(r'\D', '', account)[-4:], holder_text_match=match,
        account_type='business' if re.search(r'\b(?:business|commercial)\b', product, re.I) else 'unclear',
        notes=notes, period_start=data['start'].isoformat() if 'start' in data else '', period_end=end.isoformat(),
        source_file=pages[0].file, financial_reconciled=complete, activity_verified=complete,
        beginning_balance=data['opening']/100 if 'opening' in data else None,
        ending_balance=data['closing']/100 if 'closing' in data else None)]
