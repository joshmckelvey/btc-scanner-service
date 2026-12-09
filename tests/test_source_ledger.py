"""Synthetic-only fixtures. Optional exact-original test reads external files in place.

Run external diagnostic with SOURCE_LEDGER_ORIGINALS=/restricted/original/directory.
No application names, account IDs, descriptions, or real data are stored here.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from scanner.source_ledger import read_source_ledger_file

HOLDER = 'ORCHARD TOOLWORKS INC'
CHECK = '4000001111'
SAVE = '4000002222'
CLOSED = '4000003333'
HEADER = f"{'Date':<9}{'Transaction Detail':<66}{'Amount($)':>12}{'Balance($)':>20}"


def money(cents, dollar=False, trailing=False):
    value = f'{abs(cents) / 100:,.2f}'
    if dollar:
        value = '$' + value
    return value + ' -' if cents < 0 and trailing else '-' + value if cents < 0 else value


def row(date, description, amount=None, balance=None):
    return f'{date:<9}{description:<66}{money(amount, trailing=True) if amount is not None else "":>12}{money(balance, trailing=True) if balance is not None else "":>20}'


def columns(description='Transaction Detail'):
    return HEADER.replace('Transaction Detail', description.ljust(len('Transaction Detail')))


def title(account=CHECK, product='Business Checking', continued=False):
    return product + ' - ' + account + (' (Continued from previous page)' if continued else '')


def page_header(n, total, period='07/01/26 - 07/31/26'):
    return [f'Page {n} of {total}', 'Statement Period', period, 'Access No. 99000000', 'Statement of Account', 'For ' + HOLDER]


def fixture():
    summary = [
        'Page 1 of 3', 'Statement of Account', 'Statement Period', '07/01/26 - 07/31/26', 'Access No. 99000000',
        HOLDER, 'Navy Federal Credit Union', 'Summary of your deposit accounts',
        'Previous          Deposits/       Withdrawals/       Ending           YTD',
        'Balance           Credits         Debits             Balance          Dividends',
        'Business Checking', f'{CHECK} $100.00 $45.00 $120.00 $25.00 $0.00',
        'Mbr Business Savings', f'{SAVE} $5.00 $0.00 $0.00 $5.00 $0.00',
        'Totals $105.00 $45.00 $120.00 $30.00 $0.00',
        'Checking', title(), columns(), row('07-01', 'Beginning Balance', balance=10000),
        row('07-02', 'Transfer To Checking', -12000, -2000), '         Recipient Synthetic',
    ]
    ledger = page_header(2, 3) + [
        title(continued=True), columns(),
        row('07-06', 'Transfer From Checking', 1000, -1000),
        row('07-06', 'Deposit - ACH', 2000, 1000),
        row('07-06', 'Deposit - ACH', 1500, 2500),
        row('07-31', 'Ending Balance', balance=2500),
        'Average Daily Balance - Current Cycle: $25.00',
        'Savings', title(SAVE, 'Mbr Business Savings'), columns(),
        row('07-01', 'Beginning Balance', balance=500),
        '         No Transactions This Period', row('07-31', 'Ending Balance', balance=500),
    ]
    legal = page_header(3, 3) + ['Disclosure Information', 'Navy Federal Credit Union', 'Electronic transfer inquiries.']
    return pages_from([summary, ledger, legal])


def pages_from(bodies):
    return [SimpleNamespace(file='synthetic.pdf', page=i + 1, text='\n'.join(body), layout='\n'.join(body), ocr=False)
            for i, body in enumerate(bodies)]


def mutate(pages, index, old, new):
    pages[index].layout = pages[index].layout.replace(old, new)
    pages[index].text = pages[index].layout
    return pages


def read(pages=None):
    return read_source_ledger_file(fixture() if pages is None else pages, [HOLDER])


def assert_conflict(pages):
    results = read(pages)
    assert results is not None
    assert all(r.native_terminal_conflict for r in results)
    assert all(r.financial_reconciled is False and not r.activity_verified and not r.native_periods_complete for r in results)
    assert all(r.negative_days is None and not r.negative_days_complete for r in results)
    assert all(r.notes[0].startswith('review conflict:') for r in results)
    return results


def test_full_ledger_retains_two_accounts_and_zero_activity_savings():
    checking, savings = read()
    assert [checking.last4, savings.last4] == ['1111', '2222']
    assert [checking.gross_deposits, savings.gross_deposits] == [45, 0]
    assert checking.deposit_count == 3
    assert checking.negative_days == 4  # Thursday through Sunday, not intraday negatives
    assert savings.deposit_count == savings.negative_days == 0
    assert all(r.holder_text_match == 'yes' and r.account_type == 'business' and r.financial_reconciled and r.activity_verified and r.native_periods_complete for r in (checking, savings))
    assert checking.source_account_kind == 'checking' and savings.source_account_kind == 'savings'
    assert checking.native_source_ledger_evidence['actual_account_days'] == 31
    assert savings.native_source_ledger_evidence['posted_row_count'] == 0
    assert not checking.printed_primary and not savings.printed_primary


def test_unrelated_empty_or_other_bank_returns_none():
    assert read_source_ledger_file([], []) is None
    p = SimpleNamespace(file='unrelated.pdf', page=1, text='Other Bank account statement', layout='Other Bank account statement', ocr=False)
    assert read_source_ledger_file([p], []) is None


@pytest.mark.parametrize('kind', ['omit', 'duplicate', 'reorder', 'invalid_date', 'outside_period', 'broken_balance', 'broken_sign', 'missing_amount', 'missing_balance'])
def test_posted_row_corruption_is_terminal(kind):
    p = fixture()
    a = row('07-06', 'Transfer From Checking', 1000, -1000)
    b = row('07-06', 'Deposit - ACH', 2000, 1000)
    replacement = {
        'omit': '', 'duplicate': a + '\n' + a,
        'reorder': b + '\n' + a, 'invalid_date': a.replace('07-06', '07-32'),
        'outside_period': a.replace('07-06', '08-06'),
        'broken_balance': row('07-06', 'Transfer From Checking', 1000, -999),
        'broken_sign': row('07-06', 'Transfer From Checking', -1000, -1000),
        'missing_amount': row('07-06', 'Transfer From Checking', balance=-1000),
        'missing_balance': row('07-06', 'Transfer From Checking', amount=1000),
    }[kind]
    if kind == 'reorder':
        mutate(p, 1, a + '\n' + b, replacement)
    else:
        mutate(p, 1, a, replacement)
    assert_conflict(p)


@pytest.mark.parametrize('kind', ['omit', 'duplicate', 'reorder', 'relabel', 'wrong_total', 'mixed_file', 'ocr', 'missing_layout', 'wrong_period', 'wrong_holder', 'wrong_membership'])
def test_physical_page_corruption_is_terminal(kind):
    p = fixture()
    if kind == 'omit': p.pop(1)
    elif kind == 'duplicate': p.insert(1, copy.deepcopy(p[1]))
    elif kind == 'reorder': p[1], p[2] = p[2], p[1]
    elif kind == 'relabel': p[1].page = 1
    elif kind == 'wrong_total': mutate(p, 1, 'Page 2 of 3', 'Page 2 of 4')
    elif kind == 'mixed_file': p[1].file = 'other.pdf'
    elif kind == 'ocr': p[1].ocr = True
    elif kind == 'missing_layout': p[1].layout = ''
    elif kind == 'wrong_period': mutate(p, 1, '07/31/26', '07/30/26')
    elif kind == 'wrong_holder': mutate(p, 1, HOLDER, 'A DIFFERENT HOLDER')
    elif kind == 'wrong_membership': mutate(p, 1, '99000000', '88000000')
    assert_conflict(p)


@pytest.mark.parametrize('kind', ['summary_open', 'summary_credits', 'summary_debits', 'summary_close', 'combined_totals', 'columns', 'omit_summary_account', 'duplicate_summary_account', 'omit_ledger_account', 'duplicate_ledger_account', 'reordered_accounts', 'wrong_account', 'unknown_product', 'missing_end', 'extra_boundary', 'omit_continuation_header', 'missing_disclosure', 'post_disclosure_row'])
def test_inventory_summary_boundary_corruption_is_terminal(kind):
    p = fixture()
    if kind.startswith('summary_'):
        field = {'summary_open': '$100.00', 'summary_credits': '$45.00', 'summary_debits': '$120.00', 'summary_close': '$25.00'}[kind]
        mutate(p, 0, f'{CHECK} $100.00 $45.00 $120.00 $25.00 $0.00', f'{CHECK} $100.00 $45.00 $120.00 $25.00 $0.00'.replace(field, '$99.99'))
    elif kind == 'combined_totals': mutate(p, 0, 'Totals $105.00', 'Totals $105.01')
    elif kind == 'columns': mutate(p, 0, 'Deposits/       Withdrawals/', 'Withdrawals/    Deposits/')
    elif kind == 'omit_summary_account': mutate(p, 0, f'{SAVE} $5.00 $0.00 $0.00 $5.00 $0.00', '')
    elif kind == 'duplicate_summary_account': mutate(p, 0, f'{SAVE} $5.00 $0.00 $0.00 $5.00 $0.00', (f'{SAVE} $5.00 $0.00 $0.00 $5.00 $0.00\n') * 2)
    elif kind == 'omit_ledger_account':
        p[1].layout = p[1].layout.split('\nSavings')[0]
    elif kind == 'duplicate_ledger_account': mutate(p, 1, title(SAVE, 'Mbr Business Savings'), title() + '\n' + title(SAVE, 'Mbr Business Savings'))
    elif kind == 'reordered_accounts':
        mutate(p, 0, f'Business Checking\n{CHECK} $100.00 $45.00 $120.00 $25.00 $0.00\nMbr Business Savings\n{SAVE} $5.00 $0.00 $0.00 $5.00 $0.00', f'Mbr Business Savings\n{SAVE} $5.00 $0.00 $0.00 $5.00 $0.00\nBusiness Checking\n{CHECK} $100.00 $45.00 $120.00 $25.00 $0.00')
    elif kind == 'wrong_account': mutate(p, 1, title(continued=True), title(account='4000009999', continued=True))
    elif kind == 'unknown_product': mutate(p, 1, title(continued=True), title(product='Personal Checking', continued=True))
    elif kind == 'missing_end': mutate(p, 1, row('07-31', 'Ending Balance', balance=2500), '')
    elif kind == 'extra_boundary': mutate(p, 1, row('07-06', 'Transfer From Checking', 1000, -1000), row('07-06', 'Beginning Balance', balance=-1000))
    elif kind == 'omit_continuation_header': mutate(p, 1, title(continued=True), '')
    elif kind == 'missing_disclosure': mutate(p, 2, 'Disclosure Information', '')
    elif kind == 'post_disclosure_row': p[2].layout += '\n' + row('07-31', 'Deposit', 100, 600)
    assert_conflict(p)


def test_new_account_starts_only_on_printed_zero_opening_date():
    p = fixture()
    mutate(p, 0, f'{CHECK} $100.00 $45.00 $120.00 $25.00 $0.00', f'{CHECK} $0.00 $145.00 $120.00 $25.00 $0.00')
    mutate(p, 0, 'Totals $105.00 $45.00', 'Totals $5.00 $145.00')
    mutate(p, 0, row('07-01', 'Beginning Balance', balance=10000), row('07-08', 'Beginning Balance', balance=0))
    mutate(p, 0, row('07-02', 'Transfer To Checking', -12000, -2000), row('07-09', 'Transfer To Checking', -12000, -12000))
    mutate(p, 1, row('07-06', 'Transfer From Checking', 1000, -1000), row('07-20', 'Transfer From Checking', 11000, -1000))
    mutate(p, 1, '07-06', '07-20')
    r = read(p)[0]
    assert r.financial_reconciled
    assert r.period_start == '2026-07-08' and r.period_end == '2026-07-31'
    assert r.native_source_ledger_evidence['actual_account_days'] == 24
    assert r.negative_days == 11
    assert '2026-07-07' not in r.native_source_ledger_evidence['daily_balances_cents']


def test_later_opening_with_nonzero_previous_balance_is_not_invented():
    p = fixture()
    mutate(p, 0, row('07-01', 'Beginning Balance', balance=10000), row('07-02', 'Beginning Balance', balance=10000))
    assert_conflict(p)


def test_closed_account_retained_without_migration_merge():
    p = fixture()
    mutate(p, 1, 'Average Daily Balance - Current Cycle: $25.00', 'Average Daily Balance - Current Cycle: $25.00\nAccount Closed')
    results = read(p)
    assert len(results) == 2 and results[0].source_account_closed
    assert results[0].gross_deposits == 45 and results[0].negative_days == 4
    assert not results[1].source_account_closed


def test_wrapped_rows_both_forms_and_cross_page_continuation():
    p = fixture()
    original = row('07-06', 'Transfer From Checking', 1000, -1000)
    wrapped = row('07-06', 'Transfer From Checking') + '\n' + row('', 'continued synthetic reference', 1000, -1000)
    mutate(p, 1, original, wrapped)
    p[1].layout = p[1].layout.replace(columns() + '\n', columns() + '\n         previous recipient continuation\n', 1)
    results = read(p)
    assert all(r.financial_reconciled for r in results)
    assert results[0].deposit_count == 3


def test_numeric_before_date_fragments_match_native_october_structure():
    p = fixture()
    original = row('07-06', 'Transfer From Checking', 1000, -1000)
    numeric_first = row('', '', 1000, -1000) + '\n' + row('07-06', 'Transfer From Checking')
    mutate(p, 1, original, numeric_first)
    assert read(p)[0].financial_reconciled


@pytest.mark.parametrize('fragment', [row('', '', 100, 100), '07-08 malformed orphan date', '         wrapped' + ' ' * 80 + '1.00', 'unindented wrap', columns()])
def test_unparsed_or_orphan_rows_are_not_ignored(fragment):
    p = fixture()
    mutate(p, 1, 'Savings\n', fragment + '\nSavings\n')
    assert_conflict(p)


def test_header_variant_and_trailing_minus_without_space():
    p = fixture()
    for i in (0, 1):
        mutate(p, i, columns(), columns('Description'))
        mutate(p, i, '20.00 -', '20.00- ')
        mutate(p, i, '10.00 -', '10.00- ')
    assert read(p)[0].financial_reconciled


def test_bad_no_transactions_marker_is_terminal():
    p = fixture()
    mutate(p, 1, row('07-06', 'Transfer From Checking', 1000, -1000), '         No Transactions This Period\n' + row('07-06', 'Transfer From Checking', 1000, -1000))
    assert_conflict(p)


def test_items_paid_index_is_corroboration_not_extra_deposit_or_debit():
    p = fixture()
    mutate(p, 0, row('07-02', 'Transfer To Checking', -12000, -2000), row('07-02', 'Paid To - Synthetic Merchant', -12000, -2000))
    mutate(p, 1, 'Average Daily Balance - Current Cycle: $25.00', 'Average Daily Balance - Current Cycle: $25.00\nItems Paid\nDate Item Amount($)\n07-02 ACH 120.00')
    r = read(p)[0]
    assert r.financial_reconciled and r.gross_deposits == 45 and r.deposit_count == 3
    mutate(p, 1, '07-02 ACH 120.00', '07-02 ACH 120.01')
    assert_conflict(p)


def test_duplicate_index_row_is_terminal():
    p = fixture()
    mutate(p, 0, row('07-02', 'Transfer To Checking', -12000, -2000), row('07-02', 'Paid To - Synthetic Merchant', -12000, -2000))
    mutate(p, 1, 'Average Daily Balance - Current Cycle: $25.00', 'Average Daily Balance - Current Cycle: $25.00\nItems Paid\nDate Item Amount($)\n07-02 ACH 120.00\n07-02 ACH 120.00')
    assert_conflict(p)


def test_names_in_transaction_descriptions_do_not_match_holder():
    results = read_source_ledger_file(fixture(), ['Recipient Synthetic'])
    assert all(r.holder_text_match == 'no' for r in results)


def test_duplicate_complete_cycle_is_terminal():
    p = fixture() + fixture()
    for i, page in enumerate(p): page.page = i + 1
    assert_conflict(p)


def test_concatenated_distinct_source_periods_stay_separate():
    first, second = fixture(), fixture()
    for p in second:
        p.layout = p.layout.replace('07/01/26 - 07/31/26', '08/01/26 - 08/31/26').replace('07-', '08-')
    pages = first + second
    for i, page in enumerate(pages): page.page = i + 1
    results = read(pages)
    assert len(results) == 4 and all(r.financial_reconciled for r in results)
    assert [r.month for r in results] == ['2026-07', '2026-07', '2026-08', '2026-08']


def test_no_network_is_required(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('network prohibited')
    monkeypatch.setattr(socket, 'socket', forbidden)
    assert read()[0].financial_reconciled


@pytest.mark.skipif(not os.environ.get('SOURCE_LEDGER_ORIGINALS'), reason='external originals diagnostic is opt-in; no real fixtures in repo')
def test_exact_external_original_pdf_and_text_against_independent_audit(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('network prohibited')
    monkeypatch.setattr(socket, 'socket', forbidden)
    import pymupdf
    root = Path(os.environ['SOURCE_LEDGER_ORIGINALS'])
    manifest = json.loads((root / 'input.json').read_text())
    audit = json.loads((root / 'calculation-audit.json').read_text())
    # Execute only the existing pure coordinate-to-text function, avoiding other
    # readers/imports while the parent works on their integration files.
    extraction = (Path(__file__).parents[1] / 'scanner' / 'extract.py').read_text()
    node = next(n for n in ast.parse(extraction).body if isinstance(n, ast.FunctionDef) and n.name == 'positioned_text')
    scope = {}
    exec(ast.get_source_segment(extraction, node), scope)
    all_count = 0
    for supplied, expected in zip(manifest['files'], audit['originals'], strict=True):
        file = Path(supplied['path'])
        assert hashlib.sha256(file.read_bytes()).hexdigest() == supplied['sha256']
        with pymupdf.open(file) as doc:
            pages = [SimpleNamespace(file=supplied['originalName'], page=i + 1, ocr=False,
                                     text=p.get_text('text', sort=True), layout=scope['positioned_text'](p)) for i, p in enumerate(doc)]
        text_pages = [x for x in file.with_suffix('.txt').read_text().split('\f') if x.strip()]
        variants = [pages, [SimpleNamespace(file=supplied['originalName'], page=i + 1, ocr=False, text=x, layout=x) for i, x in enumerate(text_pages)]]
        for source_pages in variants:
            rows = read_source_ledger_file(source_pages, [manifest['business'], manifest['ownerName']])
            assert len(rows) == len(expected['accounts'])
            for result, truth in zip(rows, expected['accounts'], strict=True):
                evidence = result.native_source_ledger_evidence
                assert not result.native_terminal_conflict, result.notes
                assert result.financial_reconciled and result.activity_verified and result.native_periods_complete
                assert result.last4 == truth['last4']
                assert result.holder_text_match == 'yes'
                assert result.negative_days == truth['negative_days']
                for key in ('opening_cents', 'credits_cents', 'debits_cents', 'closing_cents'):
                    assert evidence[key] == truth[key]
                assert evidence['posted_row_count'] == truth['transaction_count']
                assert evidence['daily_balances_cents'] == {x['date']: x['closing_cents'] for x in truth['daily_balances']}
                assert evidence['posted_rows'] == [dict(date=x['date'], amount_cents=x['amount_cents'], balance_cents=x['printed_balance_cents'], page=x['page']) for x in truth['transactions']]
                assert result.period_start == truth['opening_date'] and result.period_end == truth['closing_date']
                if source_pages is pages:
                    print(expected['file'], result.month, result.last4, result.source_account_kind,
                          'credits_cents', evidence['credits_cents'], 'negative_days', result.negative_days,
                          'postings', evidence['posted_row_count'], 'days', evidence['actual_account_days'])
                    all_count += 1
    assert all_count == sum(len(o['accounts']) for o in audit['originals'])


@pytest.mark.parametrize('representation', ['parentheses', 'leading_minus', 'trailing_minus'])
def test_signed_money_encodings_preserve_exact_negative_balances(representation):
    p = fixture()
    for page in p:
        for old in ('120.00 -', '20.00 -', '10.00 -'):
            numeric = old.removesuffix(' -')
            new = {'parentheses': '(' + numeric + ')', 'leading_minus': '-' + numeric,
                   'trailing_minus': numeric + '-'}[representation]
            page.layout = page.layout.replace(old, new.rjust(len(old)))
    result = read(p)[0]
    assert result.financial_reconciled and result.negative_days == 4


def test_out_of_column_posting_date_is_not_a_description_wrap():
    p = fixture()
    mutate(p, 1, row('07-06', 'Transfer From Checking', 1000, -1000), '         ' + row('07-06', 'Transfer From Checking', 1000, -1000))
    assert_conflict(p)


def test_transaction_dates_cannot_go_backwards_even_if_cent_chain_matches():
    p = fixture()
    mutate(p, 1, row('07-06', 'Transfer From Checking', 1000, -1000), row('07-07', 'Transfer From Checking', 1000, -1000))
    assert_conflict(p)


def test_same_date_equal_amount_transactions_are_not_deduplicated():
    p = fixture()
    mutate(p, 0, '$45.00', '$40.00')
    mutate(p, 0, '$25.00', '$20.00')
    mutate(p, 0, 'Totals $105.00 $40.00 $120.00 $30.00', 'Totals $105.00 $40.00 $120.00 $25.00')
    mutate(p, 1, row('07-06', 'Deposit - ACH', 1500, 2500), row('07-06', 'Deposit - ACH', 1000, 2000))
    mutate(p, 1, row('07-31', 'Ending Balance', balance=2500), row('07-31', 'Ending Balance', balance=2000))
    result = read(p)[0]
    assert result.financial_reconciled and result.deposit_count == 3 and result.gross_deposits == 40


def test_unreadable_savings_invalidates_otherwise_verified_checking():
    p = fixture()
    mutate(p, 1, row('07-31', 'Ending Balance', balance=500), row('07-31', 'Ending Balance', balance=501))
    results = assert_conflict(p)
    assert len(results) == 2
    assert results[1].gross_deposits == 0  # printed, but explicitly NOT verified
    assert results[1].negative_days is None


def test_second_cycle_failure_does_not_leave_first_cycle_verified():
    first, second = fixture(), fixture()
    for page in second:
        page.layout = page.layout.replace('07/01/26 - 07/31/26', '08/01/26 - 08/31/26').replace('07-', '08-')
    mutate(second, 1, row('08-06', 'Deposit - ACH', 1500, 2500), '')
    combined = first + second
    for i, page in enumerate(combined):
        page.page = i + 1
    results = assert_conflict(combined)
    assert len(results) == 4


@pytest.mark.parametrize('closed,closing,error', [
    (False,-500,'early ending boundary'),
    (True,-500,'closed account has nonzero'),
])
def test_early_ending_never_shortens_unproved_negative_day_coverage(closed,closing,error):
    import datetime as dt
    from scanner.source_ledger import SourceAccount, SourceStatement, SourceRow, verify_account
    source = SourceStatement(start=dt.date(2031,7,1), end=dt.date(2031,7,31))
    account = SourceAccount(account='4000001111', product='Business Savings',
        opening=closing, credits=0, debits=0, closing=closing, ytd=0, closed=closed,
        no_activity_printed=True, rows=[
            SourceRow(dt.date(2031,7,1),'Beginning Balance',None,closing,1),
            SourceRow(dt.date(2031,7,6),'Ending Balance',None,closing,1)])
    with pytest.raises(ValueError,match=error):
        verify_account(account, source)


def test_explicit_zero_balance_closed_account_retains_actual_days_only():
    import datetime as dt
    from scanner.source_ledger import SourceAccount, SourceStatement, SourceRow, verify_account
    source = SourceStatement(start=dt.date(2031,7,1), end=dt.date(2031,7,31))
    account = SourceAccount(account='4000001111', product='Business Savings',
        opening=0, credits=0, debits=0, closing=0, ytd=0, closed=True,
        no_activity_printed=True, rows=[
            SourceRow(dt.date(2031,7,1),'Beginning Balance',None,0,1),
            SourceRow(dt.date(2031,7,6),'Ending Balance',None,0,1)])
    verify_account(account, source)
    assert len(account.balances) == 6
    assert account.closing_date == dt.date(2031,7,6)
