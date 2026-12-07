"""Synthetic root-dispatch integration; no real data, network, OCR or providers."""
import datetime as dt
from dataclasses import replace
import pytest
from scanner import extract, llm, service, vision
from test_native_chase import fixture, mutate

TODAY = dt.date(2031, 5, 7)


def setup(monkeypatch, month_pages, limited=False):
    files, by_name, calls = [], {}, []
    for index, pages in enumerate(month_pages):
        name = f'invented-native-{index}.pdf'
        by_name[name] = [replace(p, file=name) for p in pages]
        files.append((name, b'%PDF-' + str(index).encode()))
    def pages(name, data, budget, ocr):
        return by_name[name], [f'{name}: reader timeout (test budget)'] if limited else []
    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError('Terminal native file must never invoke optional reader')
    monkeypatch.setattr(extract, 'read_pdf_pages', pages)
    monkeypatch.setattr(extract, 'read_account_summary_file', lambda *args: None)
    monkeypatch.setattr(llm, 'enabled', lambda: True)
    monkeypatch.setattr(vision, 'enabled', lambda: True)
    monkeypatch.setattr(llm, 'extract', forbidden)
    monkeypatch.setattr(vision, 'read_files', forbidden)
    monkeypatch.setattr(service, 'OCR', forbidden)
    return files, calls


def test_complete_native_file_routes_one_month_to_missing_with_full_file_proof(monkeypatch):
    files, calls = setup(monkeypatch, [fixture()])
    result = service.run_scan(files, business_name='Cobalt Tools LLC', today=TODAY, test=True)
    assert result['next_screen'] == 'missing_months' and result['status'] == 'REVIEW'
    assert result['months_found'] == ['2031-04']
    assert result['avg_monthly_deposits'] == 10000
    assert result['negative_days_total'] == 3 and result['negative_days_complete']
    assert result['months'][0]['native_periods_complete'] is True
    assert result['months'][0]['activity_verified'] is True
    assert calls == []


def test_four_complete_native_files_pass_without_optional_reader(monkeypatch):
    files, calls = setup(monkeypatch, [fixture(month=m) for m in (1, 2, 3, 4)])
    result = service.run_scan(files, business_name='Cobalt Tools LLC', today=TODAY, test=True)
    assert result['status'] == 'PASS' and len(result['months']) == 4
    assert all(r['native_periods_complete'] for r in result['months'])
    assert calls == []


@pytest.mark.parametrize('damage', ['missing_page', 'missing_summary_amount', 'missing_periods', 'oldest_damage'])
def test_malformed_terminal_file_cannot_be_hidden_by_latest_three_or_optional_ai(monkeypatch, damage):
    month = 1 if damage == 'oldest_damage' else 4
    bad = fixture(month=month)
    if damage == 'missing_page':
        del bad[1]
    elif damage == 'missing_summary_amount':
        bad = mutate(bad, 'Deposits and Additions 1 10,000.00', 'Deposits and Additions 1 ???')
    elif damage == 'missing_periods':
        for p in bad:
            p.layout = p.layout.replace('March 31, 2031 through April 30, 2031', 'UNKNOWN PERIOD')
            p.text = p.layout
    else:
        bad = mutate(bad, 'Ending Balance 6 $9,540.00', 'Ending Balance 6 $9,540.01')
    companions = [fixture(month=m) for m in (1, 2, 3, 4) if m != month]
    files, calls = setup(monkeypatch, companions + [bad])
    result = service.run_scan(files, business_name='Cobalt Tools LLC', today=TODAY, test=True)
    assert result['status'] == 'REVIEW' and result['next_screen'] == 'review'
    assert result['native_reader_incomplete'] is True
    bad_rows = [r for r in result['months'] if r['source_file'] == files[-1][0]]
    assert bad_rows and all(not r['native_periods_complete'] for r in bad_rows)
    assert calls == []


def test_upstream_budget_truncation_never_emits_full_file_proof(monkeypatch):
    files, calls = setup(monkeypatch, [fixture()], limited=True)
    result = service.run_scan(files, business_name='Cobalt Tools LLC', today=TODAY, test=True)
    assert result['status'] == 'REVIEW' and result['next_screen'] == 'review'
    assert result['months'][0]['native_periods_complete'] is False
    assert result['months'][0]['negative_days_complete'] is False
    assert calls == []
