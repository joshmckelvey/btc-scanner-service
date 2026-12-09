"""Private exact-original source-evidence regressions; no PDFs enter the repo.

These tests skip when the private original manifests are unavailable. Expected
facts come from saved independent original-PDF reviews, not scanner outputs.
The current negative-day policy is <=15 averaged over selected supplied months.
Run with PYTHONDONTWRITEBYTECODE=1 and pytest -p no:cacheprovider.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path
import socket

import pytest

from scanner import llm, service, verified_backup, vision

HOME = Path('/home/ubuntu')
FIVE = HOME / 'btc-five-pack-proof-2026-12-07/manifest-private.json'
CASES = [
    # id, manifest, ET date, average, month-negative map, expected screen
    (36927055, FIVE, '2026-12-07', 123734.68,
     {'2026-08': 0, '2026-09': 0, '2026-10': 0, '2026-11': 0}, 'pass'),
    (36507056, FIVE, '2026-12-06', 36443.53,
     {'2026-08': 0, '2026-09': 0, '2026-10': 11, '2026-11': 1}, 'pass'),
    (36357055, FIVE, '2026-12-06', 22713.39,
     {'2026-08': 0, '2026-09': 0, '2026-10': 0, '2026-11': 0}, 'pass'),
    (35757055, FIVE, '2026-12-05', 42689.12,
     {'2026-07': 6, '2026-08': 10, '2026-09': 12, '2026-10': 16}, 'pass'),
    (29577056, HOME / 'btc-statement-decisions-2026-12-05/29577056/input.json',
     '2026-11-30', 12372.36,
     {'2026-07': 0, '2026-08': 6, '2026-09': 18, '2026-10': 5}, 'pass'),
]


def _originals(aid, manifest):
    if not manifest.exists():
        pytest.skip('private exact-original manifest is not present')
    data = json.loads(manifest.read_text())
    rows = data if isinstance(data, list) else [data]
    record = next(r for r in rows if r.get('appId', r.get('applicationId')) == aid)
    blobs = []
    for member in record['files']:
        path = Path(member['path'])
        if not path.exists():
            pytest.skip('private original PDF is not present')
        content = path.read_bytes()
        assert hashlib.sha256(content).hexdigest() == member['sha256']
        assert content.startswith(b'%PDF-')
        if 'size' in member:
            assert len(content) == member['size']
        if 'bytes' in member:
            assert len(content) == member['bytes']
        blobs.append((member['originalName'], content))
    return record, blobs


@pytest.fixture
def local_scan(monkeypatch):
    requests = []

    def forbidden(*args, **kwargs):
        raise AssertionError('network or external reader forbidden in exact-original test')

    def empty_backup(files, *args, **kwargs):
        requests.append(len(files))
        return [], [], None

    monkeypatch.setattr(verified_backup, 'enabled', lambda: True)
    monkeypatch.setattr(verified_backup, 'read_files', empty_backup)
    monkeypatch.setattr(llm, 'enabled', lambda: False)
    monkeypatch.setattr(vision, 'enabled', lambda: False)
    monkeypatch.setattr(llm, 'extract', forbidden)
    monkeypatch.setattr(vision, 'read_files', forbidden)
    monkeypatch.setattr(service, 'OCR', lambda *args, **kwargs: '')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket.socket, 'connect_ex', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)

    def run(aid, manifest, date):
        record, blobs = _originals(aid, manifest)
        result = service.run_scan(
            blobs, str(aid), business_name=record.get('businessName', record.get('business', '')),
            dba=record.get('dba') or '', owner_name=record.get('ownerName') or '',
            today=dt.date.fromisoformat(date), test=True,
        )
        # Re-read and hash, but never copy, rewrite or normalize the PDFs.
        _originals(aid, manifest)
        return result, requests

    return run


@pytest.mark.parametrize('aid,manifest,date,average,negatives,screen', CASES,
                         ids=[str(c[0]) for c in CASES])
def test_independently_reviewed_exact_originals_have_source_proof(
        local_scan, aid, manifest, date, average, negatives, screen):
    result, requests = local_scan(aid, manifest, date)
    assert result['next_screen'] == screen
    assert result['status'] == 'PASS'
    assert result['avg_monthly_deposits'] == pytest.approx(average, abs=.005)
    assert result['negative_days_by_month'] == negatives
    assert result['negative_days_total'] == sum(negatives.values())
    assert result['negative_days_complete'] is True
    assert result['months_missing'] == []
    assert requests == [], 'native complete originals must not request optional fallback'
    selected = [r for r in result['months'] if r['month'] in negatives]
    assert selected
    for row in selected:
        assert row['financial_reconciled'] is True
        assert row['activity_verified'] is True
        assert row['negative_days_complete'] is True
        assert row['period_start'] and row['period_end']
        assert row['source_file']
    if aid == 36357055:
        assert len(result['months']) == 8
        secondary = sorted((r for r in result['months'] if not r['printed_primary']),
                           key=lambda r: r['month'])
        assert [r['negative_days'] for r in secondary] == [0, 0, 0, 3]
    if aid == 35757055:
        rows = sorted(result['months'], key=lambda r: r['month'])
        assert [r['deposit_count'] for r in rows] == [17, 28, 29, 32]
        assert rows[-1]['period_end'] == '2026-10-30'


def test_missing_original_months_are_not_fabricated_by_complete_cycle(local_scan):
    result, requests = local_scan(36477058, FIVE, '2026-12-06')
    assert result['status'] != 'PASS'
    assert result['next_screen'] == 'missing_months'
    assert result['months_found'] == ['2026-11']
    assert result['months_missing'] == ['2026-08', '2026-09', '2026-10']
    assert len(result['months']) == 1
    row = result['months'][0]
    assert row['gross_deposits'] == 314957.80
    assert row['negative_days'] == 9  # actual cycle includes October 31
    assert row['period_start'] == '2026-10-31'
    assert row['period_end'] == '2026-11-30'
    assert row['financial_reconciled'] is True
    assert row['activity_verified'] is True
    assert row['native_periods_complete'] is True
    assert requests == []


def test_reviewed_running_ledger_recovers_facts_without_choosing_account(local_scan):
    # Independent July review documents an account migration. This test asks for
    # source facts, not an invented current-policy account-selection verdict.
    manifest = HOME / 'btc-statement-decisions-2026-12-05/24537055/input.json'
    result, _ = local_scan(24537055, manifest, '2026-11-26')
    expected = [
        ('2026-07', 14685.65, 11), ('2026-08', 37764.02, 0),
        ('2026-09', 22278.44, 0), ('2026-10', 52559.75, 0),
        ('2026-07', 2029.00, 5), ('2026-07', 0.00, 0),
        ('2026-08', 2000.00, 0), ('2026-09', 6860.03, 0),
        ('2026-10', 6468.11, 0),
    ]
    for month, deposits, negatives in expected:
        rows = [r for r in result['months']
                if r['month'] == month and r['gross_deposits'] == deposits]
        assert len(rows) == 1
        row = rows[0]
        assert row['negative_days'] == negatives
        assert row['negative_days_complete'] is True
        assert row['financial_reconciled'] is True
        assert row['activity_verified'] is True
