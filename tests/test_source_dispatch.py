"""Fictional dispatch contracts. No documents, providers, database or live transport."""
import calendar
import datetime as dt
from dataclasses import replace
from unittest.mock import Mock

import pytest
from scanner import extract, service, verified_backup, llm, vision
from scanner.rules import MonthResult

READERS = ('read_account_summary_file', 'read_source_ledger_file', 'read_counted_source_file',
           'read_cover_summary_file', 'read_category_activity_file', 'read_chase_file',
           'read_counted_cycle_file')
NEW_ROUTES = READERS[:3]
TODAY = dt.date(2031, 5, 7)


def row(month, name='complete.pdf', account='4242', negatives=0):
    ym = f'2031-{month:02d}'
    return MonthResult(ym, 10000, negative_days=negatives, negative_days_complete=True,
        confidence=.99, bank='Fictional Source Bank', last4=account, holder_text_match='yes',
        account_type='business', period_start=ym+'-01',
        period_end=ym+f'-{calendar.monthrange(2031,month)[1]:02d}', source_file=name,
        financial_reconciled=True, activity_verified=True,
        beginning_balance=1000, ending_balance=1000, notes=['source ledger reconciled'])


def setup(monkeypatch, route, rows, limited=False):
    monkeypatch.setattr(extract, 'read_pdf_pages', lambda name, *args:
        ([extract.PageText(name, 1, 'Fictional source', layout='Fictional source')],
         [name+': page budget reached'] if limited else []))
    for reader in READERS:
        monkeypatch.setattr(extract, reader, lambda *args: None)
    monkeypatch.setattr(extract, route, lambda *args: rows)
    monkeypatch.setattr(extract, 'split_statements', Mock(side_effect=AssertionError('recognized file split')))
    forbidden = Mock(side_effect=AssertionError('terminal source sent to optional reader'))
    monkeypatch.setattr(verified_backup, 'enabled', lambda: True)
    monkeypatch.setattr(verified_backup, 'read_files', forbidden)
    monkeypatch.setattr(llm, 'extract', forbidden)
    monkeypatch.setattr(vision, 'read_files', forbidden)
    monkeypatch.setattr(service, 'OCR', forbidden)
    return forbidden


def scan():
    return service.run_scan([('complete.pdf', b'%PDF-fictional')],
        business_name='Fictional Source LLC', today=TODAY, test=True)


@pytest.mark.parametrize('route', NEW_ROUTES)
def test_complete_source_is_terminal_and_has_full_file_proof(monkeypatch, route):
    rows = [row(m) for m in (1,2,3,4)]
    forbidden = setup(monkeypatch, route, rows)
    result = scan()
    assert result['status'] == 'PASS'
    assert len(result['months']) == 4
    assert all(r['native_periods_complete'] and r['activity_verified']
               and r['financial_reconciled'] for r in result['months'])
    assert not forbidden.called
    assert not extract.split_statements.called


@pytest.mark.parametrize('route', NEW_ROUTES)
@pytest.mark.parametrize('weakness', ['financial', 'activity', 'negative', 'source', 'empty', 'limited'])
def test_one_unproved_source_cannot_be_repaired_by_discarding_it(monkeypatch, route, weakness):
    rows = [row(m) for m in (1,2,3,4)]
    if weakness == 'financial':
        rows[0].financial_reconciled = False
    elif weakness == 'activity':
        rows[0].activity_verified = False
    elif weakness == 'negative':
        rows[0].negative_days_complete = False
    elif weakness == 'source':
        rows[0].source_file = 'different-original.pdf'
    elif weakness == 'empty':
        rows = []
    forbidden = setup(monkeypatch, route, rows, limited=weakness=='limited')
    result = scan()
    assert result['status'] == 'REVIEW' and result['next_screen'] == 'review'
    assert result['native_reader_incomplete'] is True
    assert all(not r['native_periods_complete'] for r in result['months'])
    assert not forbidden.called


@pytest.mark.parametrize('route', NEW_ROUTES)
def test_every_account_is_retained_and_no_primary_is_invented(monkeypatch, route):
    rows = [row(m, account=a) for m in (1,2,3,4) for a in ('4242','7373')]
    forbidden = setup(monkeypatch, route, rows)
    result = scan()
    assert result['status'] == 'REVIEW'
    assert result['conflicting_months'] == ['2031-01','2031-02','2031-03','2031-04']
    assert len(result['months']) == 8
    assert all(r['native_periods_complete'] for r in result['months'])
    assert not result.get('account_selection')
    assert not forbidden.called


@pytest.mark.parametrize('route', NEW_ROUTES)
@pytest.mark.parametrize('negatives,status', [(15,'PASS'),(16,'FAIL')])
def test_existing_fifteen_average_policy_is_unchanged(monkeypatch, route, negatives, status):
    forbidden = setup(monkeypatch, route, [row(m, negatives=negatives) for m in (1,2,3,4)])
    result = scan()
    assert result['status'] == status
    assert result['negative_days_average'] == negatives
    assert not forbidden.called


@pytest.mark.parametrize('route', NEW_ROUTES)
def test_missing_optional_oldest_is_not_invented_as_zero(monkeypatch, route):
    forbidden = setup(monkeypatch, route, [row(m, negatives=16) for m in (2,3,4)])
    result = scan()
    assert result['status'] == 'FAIL'
    assert result['negative_days_average'] == 16
    assert result['months_missing'] == ['2031-01']
    assert not forbidden.called


def test_distinct_full_account_hashes_with_same_last_four_never_collapse(monkeypatch):
    import hashlib
    rows = []
    for month in (1,2,3,4):
        for identity in ('4000001111','5000001111'):
            r = row(month, account='1111')
            r.native_source_ledger_evidence = {
                'account_key': hashlib.sha256(identity.encode()).hexdigest()}
            rows.append(r)
    forbidden = setup(monkeypatch, 'read_source_ledger_file', rows)
    result = scan()
    assert len(result['months']) == 8
    assert result['status'] == 'REVIEW'
    assert result['conflicting_months'] == ['2031-01','2031-02','2031-03','2031-04']
    assert not result.get('account_selection')
    assert not forbidden.called
