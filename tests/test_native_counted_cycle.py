"""Fictional format fixtures; optional private pack is read-only and never logged."""
import builtins
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from scanner.native_counted_cycle import _cents, _date, read_counted_cycle_file
from scanner.rules import decide, required_months

NAME = 'Juniper Workshop LLC'
ACCOUNT = 'XXXXXXXX9173'
PRODUCT = 'BUSINESS BASICS CHECKING'


def row(*cells):
    line = ''
    for edge, text in cells:
        line += ' ' * max(1, edge - len(text) - len(line)) + text
    return line


def fixture():
    header = [
        'STATEMENT OF ACCOUNT', 'ACCOUNT NO STATEMENT ENDING PAGE',
        '*****9173 04/30/2026 Page 1', NAME, '42 Fiction Lane',
        '***CHECKING***', PRODUCT + ' Images 1',
        'Account Number ' + ACCOUNT + ' Statement Dates 4/01/26 thru 4/30/26',
        'Previous Balance .61- Days in this statement period: 30',
        '1 Deposits/Credits 100.10', '2 Checks/Debits 50.00',
        'Cycle Service Charge 8.61', 'Interest Paid .00', 'Current Balance 40.88',
        'Deposits and Additions', row((10, 'Date'), (30, 'Description'), (100, 'Amount')),
        row((10, '4/02'), (45, 'Sample deposit'), (100, '100.10')),
        'Checks and Withdrawals', row((10, 'Date'), (30, 'Description'), (100, 'Amount')),
        row((10, '4/03'), (45, 'Sample withdrawal'), (100, '20.00-')),
    ]
    disclosure = ['SUGGESTIONS TO HELP YOU BALANCE YOUR BANK STATEMENT',
                  'Example Bank Electronic Fund Transfer Inquiries',
                  'Please refer to Example Bank Schedule of Fees for research fees.']
    activity = ['***CHECKING***', PRODUCT + ' ' + ACCOUNT + ' (Continued)',
                'Checks and Withdrawals', row((10, 'Date'), (30, 'Description'), (100, 'Amount')),
                row((10, '4/30'), (45, 'Service Charge'), (100, '8.00-')),
                row((10, '4/30'), (45, 'OD/ UCF Interest Charge'), (100, '.61-')),
                'Check Transactions', 'Date Serial Amount Date Serial Amount',
                '4/04 1001 30.00', '* Denotes missing check numbers',
                'Balance By Date', 'Date Balance Date Balance',
                '4/01 .61- 4/04 49.49', '4/02 99.49 4/30 40.88', '4/03 79.49']
    return [SimpleNamespace(file='fiction.pdf', page=i+1, text='\n'.join(lines),
                            layout='\n'.join(lines), ocr=False)
            for i, lines in enumerate((header, disclosure, activity, ['04/04/2026 $30.00']))]


def replace(pages, index, old, new):
    assert old in pages[index].layout
    pages[index].layout = pages[index].layout.replace(old, new)
    pages[index].text = pages[index].layout


def terminal(pages):
    result = read_counted_cycle_file(pages, [NAME])
    assert result is not None and len(result) == 1
    r = result[0]
    assert r.native_terminal_conflict
    assert not r.financial_reconciled and not r.activity_verified
    assert not r.negative_days_complete and r.negative_days is None
    return r


def test_fictional_signed_cycle_proof():
    r = read_counted_cycle_file(fixture(), [NAME])[0]
    assert (r.month, r.gross_deposits, r.negative_days) == ('2026-04', 100.10, 1)
    assert r.confidence == .95 and r.financial_reconciled and r.activity_verified
    assert r.negative_days_complete and not r.native_terminal_conflict
    assert r.bank == 'Example Bank' and r.holder_text_match == 'yes'
    assert r.account_type == 'business' and r.last4 == '9173'
    assert r.period_start == '2026-04-01' and r.period_end == '2026-04-30'
    assert r.native_counted_cycle_evidence['fee_count'] == 2


@pytest.mark.parametrize('token,cents', [('.61-', -61), ('.00', 0), ('0.01', 1),
    ('1,234.56-', -123456), ('(1,234.56)', -123456), ('-1.01', -101), ('$2.02', 202)])
def test_exact_signed_money(token, cents):
    assert _cents(token) == cents


@pytest.mark.parametrize('token', ['.6', '1,23.00', '1.001', '--1.00', '(1.00)-', '1.00x'])
def test_malformed_money(token):
    with pytest.raises(ValueError):
        _cents(token)


def test_dates():
    assert _date('12/31/26') == dt.date(2026, 12, 31)
    assert _date('2/29/2024') == dt.date(2024, 2, 29)
    with pytest.raises(ValueError):
        _date('2/29/26')


@pytest.mark.parametrize('mutation', [
    'delete_credit', 'delete_debit', 'duplicate_debit', 'corrupt_count', 'corrupt_credit',
    'corrupt_closing', 'corrupt_fee', 'corrupt_balance', 'negative_credit', 'unsigned_debit',
    'bad_date', 'outside_date', 'second_account', 'continuation_account', 'continuation_product',
    'duplicate_balance', 'missing_disclosure', 'missing_activity', 'missing_attachment',
    'reorder_pages', 'duplicate_page', 'ocr', 'missing_layout', 'unknown_financial_row',
    'unknown_summary_row', 'attachment_activity', 'attachment_corrupt', 'bad_check',
    'fee_mislabeled', 'paid_interest', 'declared_count', 'reordered_dates', 'duplicate_summary',
])
def test_corruption_is_terminal(mutation):
    p = fixture()
    if mutation == 'delete_credit': replace(p, 0, row((10,'4/02'),(45,'Sample deposit'),(100,'100.10')), '')
    elif mutation == 'delete_debit': replace(p, 0, row((10,'4/03'),(45,'Sample withdrawal'),(100,'20.00-')), '')
    elif mutation == 'duplicate_debit':
        line = row((10,'4/03'),(45,'Sample withdrawal'),(100,'20.00-'))
        replace(p, 0, line, line + '\n' + line)
    elif mutation == 'corrupt_count': replace(p, 0, '2 Checks/Debits', '3 Checks/Debits')
    elif mutation == 'corrupt_credit': replace(p, 0, '100.10', '100.11')
    elif mutation == 'corrupt_closing': replace(p, 0, 'Current Balance 40.88', 'Current Balance 40.89')
    elif mutation == 'corrupt_fee': replace(p, 0, 'Charge 8.61', 'Charge 8.60')
    elif mutation == 'corrupt_balance': replace(p, 2, '4/30 40.88', '4/30 40.89')
    elif mutation == 'negative_credit': replace(p, 0, row((10,'4/02'),(45,'Sample deposit'),(100,'100.10')), row((10,'4/02'),(45,'Sample deposit'),(100,'100.10-')))
    elif mutation == 'unsigned_debit': replace(p, 0, '20.00-', '20.00')
    elif mutation == 'bad_date': replace(p, 0, '4/03', '4/31')
    elif mutation == 'outside_date': replace(p, 0, '4/03', '3/03')
    elif mutation == 'second_account': p[2].layout += '\nAccount Number XXXXXXXX1122'
    elif mutation == 'continuation_account': replace(p, 2, ACCOUNT, 'XXXXXXXX1122')
    elif mutation == 'continuation_product': replace(p, 2, PRODUCT, 'PERSONAL CHECKING')
    elif mutation == 'duplicate_balance': replace(p, 2, '4/03 79.49', '4/03 79.49\n4/03 79.49')
    elif mutation == 'missing_disclosure': del p[1]
    elif mutation == 'missing_activity': del p[2]
    elif mutation == 'missing_attachment': del p[3]
    elif mutation == 'reorder_pages': p[1],p[2] = p[2],p[1]
    elif mutation == 'duplicate_page': p.insert(2, copy.deepcopy(p[2]))
    elif mutation == 'ocr': p[2].ocr = True
    elif mutation == 'missing_layout': p[2].layout = ''
    elif mutation == 'unknown_financial_row': p[2].layout += '\n4/30 99.00 unexplained'
    elif mutation == 'unknown_summary_row': replace(p, 0, 'Interest Paid .00', 'Mystery row 2.00\nInterest Paid .00')
    elif mutation == 'attachment_activity': p[3].layout += '\nAccount Number XXXXXXXX1122'
    elif mutation == 'attachment_corrupt': replace(p, 3, '$30.00', '$30.01')
    elif mutation == 'bad_check': replace(p, 2, '1001 30.00', '1001 30.00 junk')
    elif mutation == 'fee_mislabeled': replace(p, 2, 'Service Charge', 'Merchant Charge')
    elif mutation == 'paid_interest': replace(p, 0, 'Interest Paid .00', 'Interest Paid .01')
    elif mutation == 'declared_count': replace(p, 0, 'Page 1', 'Page 1 of 5')
    elif mutation == 'reordered_dates': replace(p, 2, '4/30', '4/02')
    elif mutation == 'duplicate_summary': p[0].layout += '\nStatement Dates 4/01/26 thru 4/30/26'
    terminal(p)


def test_unrelated():
    assert read_counted_cycle_file([], []) is None
    assert read_counted_cycle_file([SimpleNamespace(text='unrelated', layout='unrelated')], []) is None


def test_optional_private_pack_offline(monkeypatch):
    manifest_path = os.environ.get('COUNTED_CYCLE_PRIVATE_MANIFEST')
    if not manifest_path:
        pytest.skip('private immutable pack opt-in only')
    import pymupdf
    from scanner.extract import PageText, positioned_text
    manifest = json.loads(Path(manifest_path).read_text())
    def forbidden(*args, **kwargs):
        raise AssertionError('provider/network access forbidden')
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    original_import = builtins.__import__
    def guarded_import(name, *args, **kwargs):
        if name.startswith(('openai', 'anthropic', 'requests', 'httpx', 'scanner.vision', 'scanner.ai')):
            forbidden()
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded_import)
    rows, count = [], 0
    for source in manifest['files']:
        blob = Path(source['path']).read_bytes()
        assert hashlib.sha256(blob).hexdigest() == source['sha256']
        with pymupdf.open(stream=blob, filetype='pdf') as document:
            pages = [PageText('private-source.pdf', i+1, p.get_text(sort=True), False,
                              p.get_text(), positioned_text(p)) for i,p in enumerate(document)]
        result = read_counted_cycle_file(pages, [manifest['businessName']])
        assert result is not None and len(result) == 1
        r = result[0]
        assert r.financial_reconciled and r.activity_verified and r.negative_days_complete
        assert r.confidence == .95 and not r.native_terminal_conflict
        assert r.holder_text_match == 'yes' and r.account_type == 'business'
        rows.append(r)
        count += len(pages)
        assert hashlib.sha256(Path(source['path']).read_bytes()).hexdigest() == source['sha256']
    assert count == 26
    assert [(r.month, r.gross_deposits, r.negative_days) for r in sorted(rows,key=lambda x:x.month)] == [
        ('2026-08',11678.92,0), ('2026-09',14597.03,0), ('2026-10',10809.13,0), ('2026-11',7364.66,6)]
    assert decide(rows, dt.date(2026,12,8), [manifest['businessName']]).outcome == 'PASS'
    assert required_months(dt.date(2026,12,5)) == ['2026-07','2026-08','2026-09','2026-10']
    assert required_months(dt.date(2026,12,6)) == ['2026-08','2026-09','2026-10','2026-11']


def test_interleaved_checks_are_all_consumed():
    p = fixture()
    replace(p, 0, '2 Checks/Debits', '3 Checks/Debits')
    replace(p, 0, 'Images 1', 'Images 2')
    replace(p, 2, '4/04 1001 30.00', '4/04 1001 10.00 4/04 1002* 20.00')
    replace(p, 3, '04/04/2026 $30.00', '04/04/2026 $10.00 04/04/2026 $20.00')
    r = read_counted_cycle_file(p, [NAME])[0]
    assert r.financial_reconciled and r.negative_days == 1
    assert r.native_counted_cycle_evidence['check_count'] == 2


def test_see_above_check_is_not_double_counted():
    p = fixture()
    replace(p, 0, row((10,'4/03'),(45,'Sample withdrawal'),(100,'20.00-')),
            row((10,'4/03'),(45,'CK PAYMENT CHECK # 1002'),(100,'20.00-')))
    replace(p, 2, '4/04 1001 30.00', '4/04 1001 30.00 4/03 1002 -See above-')
    r = read_counted_cycle_file(p, [NAME])[0]
    assert r.financial_reconciled and r.native_counted_cycle_evidence['reference_count'] == 1
    replace(p, 2, '1002 -See above-', '1003 -See above-')
    terminal(p)


def test_transaction_payees_never_supply_product_bank_or_holder():
    p = fixture()
    replace(p, 0, row((10,'4/03'),(45,'Sample withdrawal'),(100,'20.00-')),
            row((10,'4/03'),(45,'Other Bank Personal Account'),(100,'20.00-')))
    r = read_counted_cycle_file(p, ['Other Bank'])[0]
    assert r.financial_reconciled and r.bank == 'Example Bank'
    assert r.account_type == 'business' and r.holder_text_match == 'no'


def test_policy_is_not_overridden_by_native_certification():
    seed = read_counted_cycle_file(fixture(), [NAME])[0]
    rows = []
    for month in ('2026-09', '2026-10', '2026-11'):
        r = copy.deepcopy(seed)
        r.month, r.gross_deposits, r.negative_days = month, 5000, 15
        rows.append(r)
    assert decide(rows, dt.date(2026,12,8), [NAME]).outcome == 'PASS'
    rows[-1].negative_days = 16
    assert decide(rows, dt.date(2026,12,8), [NAME]).outcome == 'DNQ_NEG_DAYS'
    rows[-1].negative_days = 15
    rows[-1].gross_deposits = 4999.97
    assert decide(rows, dt.date(2026,12,8), [NAME]).outcome == 'DNQ_LOW_REV'
    rows[-1].gross_deposits = 5000
    assert decide(rows[:-1], dt.date(2026,12,8), [NAME]).outcome == 'MISSING_ITEMS'
