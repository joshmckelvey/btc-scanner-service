"""Source-only, fail-closed FIS-style Statement of Account counted-cycle reader.

All physical PageText pages from exactly one PDF are required. None means an
unrelated format. A recognized but unproved file returns terminal review evidence.
No I/O, providers, filename inference, account selection or cross-file bridging.
"""
from __future__ import annotations

import datetime as dt
import re
from collections import Counter, defaultdict
from decimal import Decimal

from .rules import MonthResult, name_match

DATE = r"\d{1,2}/\d{1,2}"
FULLDATE = DATE + r"/\d{2}(?:\d{2})?"
NUM = r"(?:(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}|\.\d{2})"
MONEY = rf"(?:-?\$?{NUM}|\$?{NUM}-|\(\$?{NUM}\))"
ACCOUNT = r"[Xx*\d]{4,}"
SECTIONS = ("Deposits and Additions", "Checks and Withdrawals", "Check Transactions", "Balance By Date")
PAIR = re.compile(rf"({DATE})\s+({MONEY})(?=\s|$)")
CHECK = re.compile(rf"({DATE})\s+(\d+)(\*)?\s+({MONEY}|-See\s+above-)(?=\s|$)", re.I)
CAPTION = re.compile(rf"({FULLDATE})\s+(\${NUM})(?=\s|$)")


def _flat(s):
    return " ".join(s.split())


def _cents(s):
    if not re.fullmatch(MONEY, s):
        raise ValueError("malformed signed cents")
    negative = s.startswith(("-", "(")) or s.endswith("-")
    return (-1 if negative else 1) * int(Decimal(re.sub(r"[^\d.]", "", s)) * 100)


def _date(s):
    m, d, y = map(int, s.split("/"))
    return dt.date(y + 2000 if y < 100 else y, m, d)


def _posting_date(s, data):
    m, d = map(int, s.split("/"))
    candidates = [dt.date(y, m, d) for y in {data['start'].year, data['end'].year}]
    candidates = [x for x in candidates if data['start'] <= x <= data['end']]
    if len(candidates) != 1:
        raise ValueError("invalid/outside-cycle posting date")
    return candidates[0]


def _recognized(texts):
    return any(re.search(r"Statement\s+of\s+Account", t, re.I) and
               re.search(r"Deposits/Credits|Checks/Debits|Cycle\s+Service\s+Charge", t, re.I)
               for t in texts) or any(re.search(r"Balance\s+By\s+Date", t, re.I) and
               re.search(rf"{ACCOUNT}\s+\(Continued\)", t, re.I) for t in texts)


def _summary(text, data):
    lines = [line for line in text.splitlines() if line.strip()]
    headings = [i for i, line in enumerate(lines) if re.fullmatch(r"\*\*\*CHECKING\*\*\*", _flat(line))]
    if len(headings) != 1:
        raise ValueError("missing/duplicate account product marker")
    pos = headings[0]
    product = re.fullmatch(r"(.+?)\s+Images\s+(\d+)", _flat(lines[pos + 1]), re.I)
    if not product:
        raise ValueError("missing printed product/image inventory")
    data.update(product=product[1], image_count=int(product[2]))
    # Only the positioned mailing title above the financial product is eligible.
    page_rows = [i for i, line in enumerate(lines[:pos]) if re.search(r"\bPage\s+1\s*$", line, re.I)]
    if len(page_rows) != 1:
        raise ValueError("missing first-page identity")
    data['holder'] = ' '.join(_flat(x) for x in lines[page_rows[0] + 1:pos])
    head = ' '.join(_flat(x) for x in lines[:page_rows[0] + 1])
    identities = re.findall(rf"({ACCOUNT})\s+({FULLDATE})\s+Page\s+1\b", head, re.I)
    if len(identities) != 1:
        raise ValueError("ambiguous first-page account identity")
    data['header_account'], header_date = identities[0]
    patterns = [
        ('identity', rf"Account Number ({ACCOUNT}) Statement Dates ({FULLDATE}) thru ({FULLDATE})"),
        ('opening', rf"Previous Balance ({MONEY}) Days in this statement period: (\d+)"),
        ('credits', rf"(\d+) Deposits/Credits ({MONEY})"),
        ('debits', rf"(\d+) Checks/Debits ({MONEY})"),
        ('fees', rf"Cycle Service Charge ({MONEY})"),
        ('interest', rf"Interest Paid ({MONEY})"),
        ('closing', rf"Current Balance ({MONEY})"),
    ]
    hits = {}
    for offset, (key, pattern) in enumerate(patterns, pos + 2):
        hit = re.fullmatch(pattern, _flat(lines[offset]), re.I)
        if not hit:
            raise ValueError("missing/malformed/reordered summary " + key)
        hits[key] = hit
    data.update(account=hits['identity'][1], start=_date(hits['identity'][2]), end=_date(hits['identity'][3]),
                opening=_cents(hits['opening'][1]), credits=_cents(hits['credits'][2]),
                credit_count=int(hits['credits'][1]), debits=_cents(hits['debits'][2]),
                debit_count=int(hits['debits'][1]), fees=_cents(hits['fees'][1]),
                interest=_cents(hits['interest'][1]), closing=_cents(hits['closing'][1]))
    days = (data['end'] - data['start']).days + 1
    if not 20 <= days <= 35 or int(hits['opening'][2]) != days:
        raise ValueError("invalid printed cycle/day count")
    # Header processing date can precede a weekend cycle end. It does not replace
    # the explicit inclusive Statement Dates boundaries or provide extra activity.
    data['processing_date'] = _date(header_date)
    if not data['start'] <= data['processing_date'] <= data['end']:
        raise ValueError("header processing date outside explicit cycle")
    if re.sub(r'\D', '', data['header_account']) != re.sub(r'\D', '', data['account']):
        raise ValueError("summary/header account differs")
    if len(re.sub(r'\D', '', data['account'])) < 4:
        raise ValueError("insufficient account identity")
    if min(data[k] for k in ('credits', 'debits', 'fees', 'interest')) < 0:
        raise ValueError("negative gross summary component")
    if data['opening'] + data['credits'] + data['interest'] - data['debits'] - data['fees'] != data['closing']:
        raise ValueError("summary cent equation differs")
    return lines, pos + 9


def _read(pages, texts, data):
    lines, summary_end = _summary(texts[0], data)
    if [p.page for p in pages] != list(range(1, len(pages) + 1)) or len({p.file for p in pages}) != 1:
        raise ValueError("incomplete/duplicate/reordered physical source pages")
    if any(p.ocr or not p.layout for p in pages):
        raise ValueError("native positioned physical page unavailable")
    joined = '\n'.join(texts)
    if len(re.findall(rf'\bAccount\s+Number\s+{ACCOUNT}\b', joined, re.I)) != 1:
        raise ValueError("additional/missing numbered account identity")
    for label in ('Statement Dates', 'Statement of Account'):
        if len(re.findall(r'\b' + r'\s+'.join(label.split()) + r'\b', joined, re.I)) != 1:
            raise ValueError("additional/missing account or statement cycle identity")
    # A declared total, if this printer emits one, must cover physical pages.
    totals = re.findall(r"\bPage\s+(\d+)\s+of\s+(\d+)\b", '\n'.join(texts), re.I)
    if totals and (len(totals) != len(pages) or totals != [(str(i), str(len(pages))) for i in range(1, len(pages) + 1)]):
        raise ValueError("declared statement page sequence/count mismatch")
    if len(pages) < 3:
        raise ValueError("missing physical disclosure/activity pages")
    legal = _flat(texts[1])
    bank = re.findall(r"(?:^|\n)\s*(.+?)\s+Electronic\s+Fund\s+Transfer\s+Inquiries\s*(?:\n|$)", texts[1], re.I)
    fee_bank = re.findall(r"Please\s+refer\s+to\s+(.+?)\s+Schedule\s+of\s+Fees", legal, re.I)
    if (not re.search(r"SUGGESTIONS TO HELP YOU BALANCE YOUR BANK STATEMENT", legal, re.I)
            or len(bank) != 1 or fee_bank != [_flat(bank[0])]):
        raise ValueError("missing/unclassified disclosure page or institution")
    data['bank'] = _flat(bank[0])
    if re.search(rf"{FULLDATE}|\bAccount\s+Number\s+{ACCOUNT}|\d+\.\d{{2}}", legal, re.I):
        raise ValueError("unexpected account/activity on disclosure page")
    credits, debits, check_rows, captions, printed = [], [], [], [], {}
    active, rank, annex = None, -1, False
    seen = set()
    last_dates = {}
    pending = None
    headers = None
    all_check_serials = set()

    def finish():
        nonlocal pending
        if pending is not None:
            (credits if pending[0] == SECTIONS[0] else debits).append(tuple(pending[1:]))
            pending = None

    for index, text in enumerate(texts):
        if index == 1:
            continue
        body = text.splitlines()
        if index == 0:
            body = lines[summary_end:]
        else:
            body = [line for line in body if line.strip() and _flat(line) != '***CHECKING***']
            product = re.fullmatch(rf"(.+?)\s+({ACCOUNT})\s+\(Continued\)", _flat(body[0]), re.I) if body else None
            if product:
                if annex or product[1] != data['product'] or product[2] != data['account']:
                    raise ValueError("continuation product/account/order conflict")
                body = body[1:]
                active, headers = None, None
            else:
                finish()
                if SECTIONS[3] not in seen:
                    raise ValueError("unclassified physical page before ledger completion")
                annex = True
                if not body:
                    raise ValueError("empty/unidentified attachment page")
                for line in body:
                    hits = list(CAPTION.finditer(line))
                    if not hits or CAPTION.sub('', line).strip():
                        raise ValueError("unclassified or account/activity content on attachment page")
                    for hit in hits:
                        date, amount = _date(hit[1]), _cents(hit[2])
                        if not data['start'] <= date <= data['end']:
                            raise ValueError("attachment date outside cycle")
                        captions.append((date, amount))
                continue
        for line in body:
            s = _flat(line)
            if not s or re.fullmatch(r'_+', s):
                continue
            if s in SECTIONS:
                new_rank = SECTIONS.index(s)
                if new_rank != rank:
                    finish()
                if new_rank < rank or (new_rank == rank and active is not None):
                    raise ValueError("duplicate/reordered financial section")
                active, rank, headers = s, new_rank, None
                seen.add(s)
                continue
            if active is None:
                # First-page overdraft/returned-item disclosure is non-ledger;
                # consume only its known positioned table, never account rows.
                disclosure = _flat(s.replace('|', ' '))
                if index == 0 and (re.fullmatch(r'[|_ ]+', s) or
                    disclosure in ('Total For Total', 'This Period Year-to-Date') or
                    re.fullmatch(rf'(?:Overdraft|Return) item fees \${NUM} \${NUM}', disclosure, re.I)):
                    continue
                raise ValueError("unclassified native financial content")
            if active in SECTIONS[:2]:
                if s == 'Date Description Amount':
                    if headers is not None:
                        raise ValueError("duplicate transaction column header")
                    headers = (line.index('Date') + 4, line.rfind('Amount') + 6)
                    continue
                if headers is None:
                    raise ValueError("missing transaction column header")
                dated = re.match(rf'^\s*({DATE})(?=\s)', line)
                if dated and dated.end(1) <= headers[0] + 3:
                    finish()
                    hit = re.fullmatch(rf'\s*({DATE})\s+(.+?)\s+({MONEY})\s*', line)
                    if not hit or abs(len(line.rstrip()) - headers[1]) > 3:
                        raise ValueError("malformed/out-of-column transaction row")
                    date, amount = _posting_date(hit[1], data), _cents(hit[3])
                    if (active == SECTIONS[0] and amount < 0) or (active == SECTIONS[1] and amount >= 0):
                        raise ValueError("transaction sign conflicts with printed section")
                    if active in last_dates and date < last_dates[active]:
                        raise ValueError("reordered posting dates")
                    last_dates[active] = date
                    pending = [active, date, amount, _flat(hit[2])]
                else:
                    # Wrapped descriptions may cross physical pages. Any content
                    # in the posting-date or amount columns is NOT a wrap.
                    if len(line) - len(line.lstrip()) < headers[0] - 2 or len(line.rstrip()) >= headers[1] - 4:
                        raise ValueError("unparsed transaction/date/amount row")
                    if pending is None:
                        raise ValueError("orphan transaction description")
                    pending[3] += ' ' + s
                continue
            if active == SECTIONS[2]:
                if re.fullmatch(r'(?:Date Serial Amount)(?: Date Serial Amount)*', s):
                    if headers is not None:
                        raise ValueError("duplicate check columns")
                    headers = True
                    continue
                if s == '* Denotes missing check numbers':
                    continue
                hits = list(CHECK.finditer(line))
                if not headers or not hits or CHECK.sub('', line).strip():
                    raise ValueError("unparsed/partial multi-column check row")
                for hit in hits:
                    date, serial = _posting_date(hit[1], data), hit[2]
                    if serial in all_check_serials:
                        raise ValueError("duplicate check serial")
                    all_check_serials.add(serial)
                    value = None if re.fullmatch(r'-See\s+above-', hit[4], re.I) else _cents(hit[4])
                    if value is not None and value < 0:
                        raise ValueError("negative check amount")
                    check_rows.append((date, value, serial))
                continue
            if active == SECTIONS[3]:
                if re.fullmatch(r'(?:Date Balance)(?: Date Balance)*', s):
                    if headers is not None:
                        raise ValueError("duplicate balance columns")
                    headers = True
                    continue
                hits = list(PAIR.finditer(line))
                if not headers or not hits or PAIR.sub('', line).strip():
                    raise ValueError("unparsed/partial multi-column balance row")
                for hit in hits:
                    date = _posting_date(hit[1], data)
                    if date in printed:
                        raise ValueError("duplicate printed balance date")
                    printed[date] = _cents(hit[2])
    finish()
    if not {SECTIONS[0], SECTIONS[1], SECTIONS[3]}.issubset(seen):
        raise ValueError("missing counted ledger/balance section")
    # See-above checks are index references, not extra postings. Require a unique
    # explicitly numbered CK PAYMENT description and matching posting date.
    referenced = set()
    for date, amount, serial in check_rows:
        if amount is None:
            matches = [i for i, row in enumerate(debits) if row[0] == date and re.search(rf'\bCHECK\s*#\s*{re.escape(serial)}\b', row[2], re.I)]
            if len(matches) != 1 or matches[0] in referenced:
                raise ValueError("unproved/duplicate see-above check reference")
            referenced.add(matches[0])
        else:
            debits.append((date, -amount, 'CHECK #' + serial))
    fees = [row for row in debits if re.fullmatch(r'Service Charge|OD/\s*UCF Interest Charge', row[2], re.I)]
    ordinary = [row for row in debits if row not in fees]
    if -sum(row[1] for row in fees) != data['fees']:
        raise ValueError("explicit dated cycle-fee rows differ from summary")
    if (len(credits), sum(row[1] for row in credits)) != (data['credit_count'], data['credits']):
        raise ValueError("complete credit count/cents mismatch")
    if (len(ordinary), -sum(row[1] for row in ordinary)) != (data['debit_count'], data['debits']):
        raise ValueError("complete ordinary debit/check count/cents mismatch")
    # This supported family prints interest separately. A nonzero paid interest
    # needs an explicit independent ledger schema, not an invented posting date.
    if data['interest']:
        raise ValueError("nonzero paid interest has no separately proved posting schema")
    net = defaultdict(int)
    for date, amount, description in credits + debits:
        net[date] += amount
    balances, run = {}, data['opening']
    for offset in range((data['end'] - data['start']).days + 1):
        date = data['start'] + dt.timedelta(days=offset)
        run += net.get(date, 0)
        balances[date] = run
    if run != data['closing'] or not printed or not set(net).issubset(printed):
        raise ValueError("complete ledger ending/posting-date corroboration missing")
    if any(balances[date] != amount for date, amount in printed.items()):
        raise ValueError("printed sparse EOD balance differs from complete ledger")
    if balances[max(printed)] != data['closing']:
        raise ValueError("last printed EOD does not corroborate ending")
    inventory = Counter((date, abs(amount)) for date, amount, _ in credits + debits)
    if len(captions) != data['image_count']:
        raise ValueError("physical image attachment inventory count mismatch")
    for caption in captions:
        inventory[caption] -= 1
        if inventory[caption] < 0:
            raise ValueError("attachment caption has no unique counted ledger posting")
    data.update(balances=balances, printed=printed, posting_count=len(credits) + len(debits),
                fee_count=len(fees), check_count=len(check_rows), reference_count=len(referenced))


def read_counted_cycle_file(pages, name_candidates):
    """Return None if unrelated, otherwise terminal list[MonthResult]."""
    if not pages:
        return None
    texts = [p.layout or p.text for p in pages]
    if not _recognized(texts):
        return None
    data = dict(bank='', holder='', account='', product='')
    issues = []
    # Preserve only explicit unique cycle provenance on corrupt recognized files.
    periods = re.findall(rf'Statement\s+Dates\s+({FULLDATE})\s+thru\s+({FULLDATE})', '\n'.join(texts), re.I)
    if len(periods) == 1:
        try:
            data.update(start=_date(periods[0][0]), end=_date(periods[0][1]))
        except ValueError:
            pass
    try:
        _read(pages, texts, data)
    except (ValueError, IndexError, KeyError, ArithmeticError) as exc:
        issues.append(str(exc) or 'unproved counted-cycle source')
    valid = not issues
    start, end = data.get('start'), data.get('end')
    midpoint = start + (end - start) / 2 if start and end else None
    row = MonthResult(month=midpoint.strftime('%Y-%m') if midpoint else '',
        gross_deposits=data['credits'] / 100 if 'credits' in data else None,
        deposit_count=data.get('credit_count'),
        negative_days=sum(value < 0 for value in data['balances'].values()) if valid else None,
        negative_days_complete=valid, confidence=.95 if valid else .6,
        bank=data['bank'], last4=re.sub(r'\D', '', data['account'])[-4:],
        holder_text_match=name_match(name_candidates, data['holder']) if name_candidates else 'no',
        account_type='business' if re.search(r'\b(?:business|commercial)\b', data['product'], re.I) else 'unclear',
        notes=(["native counted-cycle all physical pages and single-account identity verified",
                "complete printed credit/debit counts and cents proved; explicitly posted cycle fees excluded from ordinary debit count",
                "every sparse EOD matches the complete counted ledger; all actual cycle days reconstructed without cross-file carry",
                "image inventory captions corroborated against counted ledger; see-above checks counted once"] if valid else
               ['review conflict: native counted-cycle ' + issue for issue in issues]),
        period_start=start.isoformat() if start else '', period_end=end.isoformat() if end else '',
        source_file=pages[0].file, financial_reconciled=valid, activity_verified=valid,
        beginning_balance=data['opening'] / 100 if 'opening' in data else None,
        ending_balance=data['closing'] / 100 if 'closing' in data else None)
    row.native_terminal_conflict = not valid
    row.native_counted_cycle_evidence = {key: data.get(key) for key in
        ('credit_count', 'credits', 'debit_count', 'debits', 'fees', 'fee_count', 'interest',
         'posting_count', 'image_count', 'check_count', 'reference_count')}
    row.native_counted_cycle_evidence.update(physical_pages=len(pages),
        printed_balance_count=len(data.get('printed', {})), actual_cycle_days=len(data.get('balances', {})))
    return [row]
