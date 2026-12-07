"""Synthetic bank layouts only; network/provider access is forbidden in every test."""
import asyncio
import datetime as dt
import threading
import time
from dataclasses import replace

import pytest

from scanner.bank_daily import gulf_daily
from scanner.rules import MonthResult, decide, primary_account_selection
from scanner import api, extract, llm, service, vision


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(llm, 'enabled', lambda: False)
    monkeypatch.setattr(vision, 'enabled', lambda: False)
    monkeypatch.setattr(service, 'OCR', None)


START, END = dt.date(2026, 11, 1), dt.date(2026, 11, 30)
SUMMARY = dict(beginning=100, ending=50.02, deposits=200.02, debits=250,
               deposit_count=2, debit_count=2)
TABLE = '''DEPOSITS AND ADDITIONS
11/02 Synthetic credit 200.00
11/03 Synthetic cents .02
CHECKS AND WITHDRAWALS
11/02 Synthetic debit 150.00-
CHECKS IN SERIAL NUMBER ORDER
11/03 12345 100.00
DAILY BALANCE INFORMATION
11/02 150.00 11/03 50.02
'''


def proof(table=TABLE, summary=None):
    return gulf_daily(table, START, END, summary or SUMMARY)


def test_complete_postings_not_sparse_table_prove_nonposting_days():
    result = proof()
    assert result['complete'] and result['negative_days'] == 0
    assert (result['credit_count'], result['debit_count']) == (2, 2)
    sparse = TABLE[TABLE.index('DAILY BALANCE INFORMATION'):]
    assert not proof(sparse)['complete']


def test_repeated_dates_use_independent_ledger_not_last_highest_or_first():
    for extra in ['11/03 999.00\n', '11/03 49.02\n', '11/03 90.00 11/03 45.00\n']:
        result = proof(TABLE + extra)
        assert result['complete'] and result['negative_days'] == 0
        assert result['repeated_dates'] == ['2026-11-03']
    assert not proof(TABLE.replace('11/03 50.02', '11/03 50.03'))['complete']


def test_decimal_only_trailing_negative_sign_and_calendar_count():
    table = TABLE.replace('11/03 12345 100.00', '11/03 12345 150.68')
    table = table.replace('11/03 50.02', '11/03 .66-')
    result = proof(table, dict(SUMMARY, debits=300.68, ending=-.66))
    assert result['complete'] and result['negative_days'] == 28


@pytest.mark.parametrize('old,new', [
    ('11/03 Synthetic cents .02\n', ''),
    ('11/03 Synthetic cents .02', '11/03 Synthetic cents .03'),
    ('11/03 Synthetic cents .02', '11/03 Synthetic cents .002'),
    ('11/03 Synthetic cents .02', '11/03 Synthetic cents .02-'),
    ('11/03 12345 100.00', '11/03 12345 100.00 11/03 12345 100.00'),
    ('11/03 12345 100.00', '11/03 12345 100.00-'),
    ('11/03 12345 100.00', '11/31 12345 100.00'),
    ('11/03 12345 100.00', '10/31 12345 100.00'),
    ('11/03 50.02', '11/03 50.021'),
    ('11/03 50.02', ''),
    ('CHECKS IN SERIAL NUMBER ORDER', 'UNKNOWN CHECK SECTION'),
])
def test_malformed_missing_duplicate_or_conflicting_bank_rows_fail_closed(old, new):
    assert not proof(TABLE.replace(old, new))['complete']


@pytest.mark.parametrize('key', ['deposit_count', 'debit_count', 'deposits', 'debits', 'ending'])
def test_independent_count_total_or_net_mismatch_never_certifies_daily(key):
    summary = dict(SUMMARY)
    summary[key] += 1
    assert not proof(summary=summary)['complete']


def account_rows():
    rows = []
    for month in range(8, 12):
        end = dt.date(2026, month + 1, 1) - dt.timedelta(days=1)
        for last4, primary, deposits in [('1111', True, 8000), ('2222', False, 90000)]:
            rows.append(MonthResult(month=f'2026-{month:02}', gross_deposits=deposits,
                negative_days=0 if primary else 15, negative_days_complete=True, confidence=.99,
                bank='Wells Fargo', last4=last4, holder_text_match='yes', account_type='business',
                source_file=f'synthetic-{month}.pdf', period_start=f'2026-{month:02}-01', period_end=end.isoformat(),
                financial_reconciled=True, printed_primary=primary, native_combined=True,
                activity_verified=True, beginning_balance=100, ending_balance=100,
                notes=['review conflict: multiple accounts or statement periods for one month']))
    return rows


def test_printed_primary_continuity_not_highest_revenue_or_secondary_negative_days():
    rows = account_rows()
    decision = decide(rows, dt.date(2026, 12, 7), [])
    assert decision.status == 'PASS'
    assert decision.detail['avg_monthly_deposits'] == 8000
    assert decision.detail['account_selection']['account_last4'] == '1111'
    assert decision.detail['account_selection']['other_accounts'] == ['2222']
    assert len(rows) == 8 and rows[1].negative_days == 15


@pytest.mark.parametrize('change', [
    {'printed_primary': False}, {'printed_primary': True, 'last4': '3333'},
    {'beginning_balance': 100.01}, {'holder_text_match': 'partial'},
    {'activity_verified': False}, {'native_combined': False},
    {'negative_days_complete': False}, {'financial_reconciled': False},
    {'period_start': '2026-09-02'}, {'source_file': 'different-source.pdf'},
])
def test_primary_policy_requires_all_accounts_complete_consistent_and_continuous(change):
    rows = account_rows()
    rows[2] = replace(rows[2], **change)
    assert primary_account_selection(rows) is None
    assert decide(rows, dt.date(2026, 12, 7), []).status == 'REVIEW'


def test_true_reader_conflict_is_not_suppressed_by_primary_policy():
    rows = account_rows()
    rows[0].notes.append('review conflict: readers disagree for same statement')
    assert decide(rows, dt.date(2026, 12, 7), []).status == 'REVIEW'


def test_api_outer_deadline_preserves_published_evidence_and_keeps_input_owned(monkeypatch):
    monkeypatch.setattr(api, '_pending', 0)
    monkeypatch.setattr(api, '_lane', asyncio.Semaphore(1))
    started, finish = threading.Event(), threading.Event()
    def slow(blobs, *args, progress=None, **kwargs):
        snapshot = service.review_result('synthetic', True, error='scan_timeout')
        snapshot.update(months=[{'month': '2026-11', 'gross_deposits': 8000}], months_found=['2026-11'], partial_result=True)
        progress(snapshot)
        started.set()
        finish.wait(1)
        assert blobs[0][1] == b'preserved'
        return snapshot
    monkeypatch.setattr(api, 'run_scan', slow)
    async def run():
        assert api._reserve()
        blobs = [('synthetic.pdf', b'preserved')]
        result = await api._execute(blobs, ('synthetic', '', '', '', None, True), time.monotonic() + .05)
        assert started.is_set() and result['status'] == 'REVIEW' and result['partial_result']
        assert result['months'][0]['gross_deposits'] == 8000
        assert blobs and api._pending == 1
        finish.set()
        for _ in range(100):
            if not api._pending:
                break
            await asyncio.sleep(.01)
        assert not blobs and api._pending == 0
    asyncio.run(run())


def test_service_checkpoint_never_promotes_partial_pass_or_shares_notes(monkeypatch):
    rows = account_rows()
    def fake(files, names, ocr, progress=None):
        progress(rows, ['synthetic native evidence'], 0, True, None)
        rows[0].notes.append('later mutation')
        return rows, [], 0, True, None
    monkeypatch.setattr(service, 'scan_files', fake)
    snapshots = []
    result = service.run_scan([], business_name='Synthetic LLC', today=dt.date(2026, 12, 7), test=True, progress=snapshots.append)
    assert result['status'] == 'PASS'
    assert snapshots[0]['status'] == 'REVIEW' and snapshots[0]['next_screen'] == 'review'
    assert snapshots[0]['months_found'] == ['2026-08', '2026-09', '2026-10', '2026-11']
    assert all('later mutation' not in row['notes'] for row in snapshots[0]['months'])


def wells_table():
    def row(prefix, credit='', debit='', balance=''):
        return prefix.ljust(40) + credit.rjust(20) + debit.rjust(20) + balance.rjust(20)
    return '\n'.join([
        'Statement period activity summary', 'Withdrawals/Debits -250.00',
        'Transaction history', row('Date Description', 'Credits', 'Debits', 'balance'),
        row('11/2 Synthetic credit', '200.00', '', '300.00'),
        row('11/3 Synthetic debit', '', '250.00', '50.00'),
        row('Totals', '200.00', '250.00'),
    ])


def test_wells_native_credit_debit_columns_and_all_running_balances_reconcile():
    txns, daily, reconciled, complete, issues = extract.parse_wells_transactions(
        wells_table(), START, END, 100, 50, 200)
    assert len(txns) == 2 and len(daily) == 2
    assert reconciled and complete and not issues


@pytest.mark.parametrize('kind', ['missing_total', 'duplicate_total', 'one_cent', 'date_order'])
def test_wells_missing_duplicate_totals_cent_error_and_chronology_fail_closed(kind):
    text = wells_table()
    if kind == 'missing_total':
        text = text.rsplit('\n', 1)[0]
    elif kind == 'duplicate_total':
        text += '\nTransaction history\n' + text.splitlines()[-1]
    elif kind == 'one_cent':
        text = text.replace('250.00', '250.01', 1)
    else:
        text = text.replace('11/2 Synthetic credit', '11/4 Synthetic credit')
    _, _, reconciled, complete, issues = extract.parse_wells_transactions(text, START, END, 100, 50, 200)
    assert not reconciled and not complete and issues
