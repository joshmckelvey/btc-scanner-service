import datetime as dt
import json
import pytest
from scanner.rules import MonthResult, decide, required_months, accepted_windows
from scanner.service import run_scan, review_result


def rows(months, **changes):
    defaults = dict(gross_deposits=9000, negative_days=0, negative_days_complete=True,
                    confidence=.95, account_type='business', holder_text_match='yes')
    defaults.update(changes)
    return [MonthResult(month=m, **defaults) for m in months]


@pytest.mark.parametrize('day', [1, 3, 5])
def test_grace_accepts_older_and_newer_complete_packs(day):
    today = dt.date(2026, 12, day)
    old = ['2026-07', '2026-08', '2026-09', '2026-10']
    new = ['2026-08', '2026-09', '2026-10', '2026-11']
    assert accepted_windows(today) == [old, new]
    for pack in (old, old[1:], new, new[1:]):
        assert decide(rows(pack), today, ['Test LLC']).status == 'PASS'


@pytest.mark.parametrize('month', range(1, 13))
def test_every_month_advances_on_sixth(month):
    fifth = required_months(dt.date(2027, month, 5))
    sixth = required_months(dt.date(2027, month, 6))
    assert fifth[1:] == sixth[:-1]
    assert len(accepted_windows(dt.date(2027, month, 6))) == 1


@pytest.mark.parametrize('gap', [1, 2, 3])
def test_middle_or_newest_gap_never_passes(gap):
    today = dt.date(2026, 12, 6)
    req = required_months(today)
    d = decide(rows([m for i, m in enumerate(req) if i != gap]), today, ['Test LLC'])
    assert d.outcome == 'MISSING_ITEMS'
    assert d.detail['months_missing'] == [req[gap]]
    assert d.detail['avg_monthly_deposits'] == 9000


def test_unknown_negative_days_are_null_even_with_legacy_pass_setting(monkeypatch):
    monkeypatch.setenv('NEG_UNKNOWN_POLICY', 'pass')
    d = decide(rows(required_months(dt.date(2026, 12, 6)), negative_days=None, negative_days_complete=False), dt.date(2026, 12, 6), [])
    assert d.status == 'REVIEW'
    assert d.detail['negative_days_total'] is None
    assert d.detail['negative_days_known_total'] == 0


@pytest.mark.parametrize('bad', [True, -1, 0.5, float('nan'), float('inf')])
def test_invalid_negative_counts_cannot_pass(bad):
    d = decide(rows(required_months(dt.date(2026, 12, 6)), negative_days=bad), dt.date(2026, 12, 6), [])
    assert d.status == 'REVIEW' and d.detail['negative_days_total'] is None


@pytest.mark.parametrize('bad', [True, -1, float('nan'), float('inf')])
def test_invalid_deposits_cannot_pass(bad):
    assert decide(rows(required_months(dt.date(2026, 12, 6)), gross_deposits=bad), dt.date(2026, 12, 6), []).status != 'PASS'


def test_duplicate_account_period_not_double_counted():
    req = required_months(dt.date(2026, 12, 6))
    pack = rows(req, bank='Test Bank', last4='1234')
    d = decide(pack + rows(req, bank='Test Bank', last4='1234'), dt.date(2026, 12, 6), [])
    assert d.status == 'PASS' and d.detail['avg_monthly_deposits'] == 9000 and d.detail['negative_days_total'] == 0


def test_multiple_accounts_or_conflicting_totals_need_review():
    req = required_months(dt.date(2026, 12, 6))
    for extra in (rows(req[:1], last4='9876'), rows(req[:1], gross_deposits=10000)):
        d = decide(rows(req) + extra, dt.date(2026, 12, 6), [])
        assert d.status == 'REVIEW' and d.detail['avg_monthly_deposits'] is None
        assert d.detail['conflicting_months'] == req[:1]


def test_unreconciled_ai_cannot_pass_but_keeps_estimated_figures():
    req = required_months(dt.date(2026, 12, 6))
    d = decide(rows(req, notes=['read by AI reader'], financial_reconciled=False), dt.date(2026, 12, 6), [])
    assert d.status == 'REVIEW' and d.detail['avg_monthly_deposits'] == 9000


def test_personal_high_deposits_stay_review_with_financial_readings():
    req = required_months(dt.date(2026, 12, 6))
    d = decide(rows(req, account_type='personal', holder_text_match='no', gross_deposits=20000, negative_days=2), dt.date(2026, 12, 6), [])
    assert d.status == 'REVIEW'
    assert d.detail['account_type'] == 'personal'
    assert d.detail['avg_monthly_deposits'] == 20000 and d.detail['negative_days_total'] == 8


def test_personal_dba_is_distinct_from_unproven_personal_account():
    d = decide(rows(required_months(dt.date(2026, 12, 6)), account_type='personal'), dt.date(2026, 12, 6), [])
    assert d.status == 'PASS' and d.detail['account_type'] == 'personal_dba'


def test_error_always_has_compatible_neutral_screen(monkeypatch):
    monkeypatch.setattr('scanner.service.scan_files', lambda *args: (_ for _ in ()).throw(RuntimeError('private data must not be shown')))
    r = run_scan([], 'test', test=True)
    assert r['status'] == 'REVIEW' and r['next_screen'] == 'review' and r['screen_message']
    assert 'private data' not in json.dumps(r)
    json.dumps(review_result(), allow_nan=False)


def test_reader_conflict_note_cannot_be_hidden_by_deduplication():
    req = required_months(dt.date(2026, 12, 6))
    d = decide(rows(req, notes=['review conflict: readers disagree for same statement']), dt.date(2026, 12, 6), [])
    assert d.status == 'REVIEW' and d.detail['conflicting_months'] == req


def test_incomplete_native_evidence_cannot_produce_financial_dnq():
    req = required_months(dt.date(2026, 12, 6))
    d = decide(rows(req, gross_deposits=1000, notes=['incomplete file read; needs review']), dt.date(2026, 12, 6), [])
    assert d.status == 'REVIEW'


def test_matching_verified_balance_read_can_fill_unknown_count():
    req = required_months(dt.date(2026, 12, 6))
    native = rows(req, financial_reconciled=True, negative_days=None, negative_days_complete=False)
    balance = rows(req, financial_reconciled=True, confidence=.92)
    d = decide(native + balance, dt.date(2026, 12, 6), [])
    assert d.status == 'PASS' and d.detail['negative_days_total'] == 0
