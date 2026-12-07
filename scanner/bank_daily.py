"""Bank-native daily proof, independent of optional readers and favorable balances."""
from __future__ import annotations
import datetime as dt
import re
from decimal import Decimal

# Include bank-printed decimal-only amounts; suffix sign must be consumed.
NUMBER = r"\$?(?:\d{1,3}(?:,\d{3})*|\d+)?\.\d{2}"
AMOUNT = rf"(?:{NUMBER}-|\({NUMBER}\)|-?{NUMBER})"


def cents(value):
    return int(Decimal(str(value)).quantize(Decimal('.01')) * 100)


def token_cents(token):
    sign = -1 if token.startswith(('-', '(')) or token.endswith('-') else 1
    return sign * int(Decimal(re.sub(r'[^\d.]', '', token)) * 100)


def gulf_daily(text, start, end, summary):
    """Verify exhaustive posted credits/debits/checks, then reconstruct every day.

    Paper checks are a separate nonoverlapping bank section. Counts AND both
    totals AND net must tie exactly. Every printed daily date must corroborate
    the reconstructed EOD; repeated alternatives never determine that EOD.
    """
    sections = {'DEPOSITS AND ADDITIONS': 'credit', 'CHECKS AND WITHDRAWALS': 'debit',
                'CHECKS IN SERIAL NUMBER ORDER': 'check', 'DAILY BALANCE INFORMATION': 'daily'}
    active = None
    seen = set()
    txns, printed, issues = [], {}, []
    checks = set()

    def date(month, day):
        result = dt.date(end.year if int(month) == end.month else start.year, int(month), int(day))
        if not start <= result <= end:
            raise ValueError('outside printed cycle')
        return result

    for line in text.splitlines():
        row = ' '.join(line.split())
        if row in sections:
            active = sections[row]
            seen.add(active)
            continue
        if not active or not re.match(r'^\d{1,2}/\d{1,2}\b', row):
            continue
        try:
            if active in ('credit', 'debit'):
                match = re.fullmatch(r'(\d{1,2})/(\d{1,2})\s+.+?\s+(' + AMOUNT + r')', row)
                if not match:
                    raise ValueError('malformed dated transaction')
                value = token_cents(match[3])
                if (active == 'credit' and value < 0) or (active == 'debit' and value > 0):
                    raise ValueError('transaction sign conflicts with section')
                txns.append((date(match[1], match[2]), value, active))
            else:
                pattern = (r'(\d{1,2})/(\d{1,2})\s+(\d+)\*?\s+(' + AMOUNT + r')'
                           if active == 'check' else r'(\d{1,2})/(\d{1,2})\s+(' + AMOUNT + r')')
                matches = list(re.finditer(pattern, row))
                remainder = re.sub(pattern, '', row).strip()
                if not matches or remainder:
                    raise ValueError('malformed check or daily row')
                for match in matches:
                    d = date(match[1], match[2])
                    value = token_cents(match[4] if active == 'check' else match[3])
                    if active == 'check':
                        if value < 0 or match[3] in checks:
                            raise ValueError('negative or duplicate serial check')
                        checks.add(match[3])
                        txns.append((d, -value, 'debit'))
                    else:
                        printed.setdefault(d, set()).add(value)
        except ValueError as error:
            issues.append(str(error))

    credits = [a for _, a, kind in txns if kind == 'credit']
    debits = [-a for _, a, kind in txns if kind == 'debit']
    if seen != {'credit', 'debit', 'check', 'daily'}:
        issues.append('missing bank activity/check/daily section')
    if (len(credits) != summary.get('deposit_count') or len(debits) != summary.get('debit_count')
            or sum(credits) != cents(summary['deposits']) or sum(debits) != cents(summary['debits'])):
        issues.append('bank activity counts or credits/debits differ from printed summary')
    net = {}
    for d, amount, _ in txns:
        net[d] = net.get(d, 0) + amount
    run = cents(summary['beginning'])
    daily = {}
    for i in range((end - start).days + 1):
        d = start + dt.timedelta(days=i)
        run += net.get(d, 0)
        daily[d] = run
    if run != cents(summary['ending']):
        issues.append('reconstructed ending differs from printed summary')
    if not printed or any(daily[d] not in values for d, values in printed.items()):
        issues.append('printed daily balance differs from independent complete transaction reconstruction')
    # Every transaction posting date has independent bank daily corroboration.
    if not set(net).issubset(printed):
        issues.append('posting dates missing printed daily corroboration')
    repeated = sorted(d.isoformat() for d, values in printed.items() if len(values) > 1)
    return {'complete': not issues, 'negative_days': sum(a < 0 for a in daily.values()) if not issues else None,
            'issues': list(dict.fromkeys(issues)), 'repeated_dates': repeated,
            'credit_count': len(credits), 'debit_count': len(debits)}
