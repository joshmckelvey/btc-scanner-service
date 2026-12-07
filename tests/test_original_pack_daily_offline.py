"""Local-only integration proof. Original PDFs are read-only, never fixtures/copied.

Skips outside the private repair sandbox; external readers are forbidden even if
credentials happen to exist. No HTTP/API invocation, database, or document edits.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest

from scanner import extract, llm, service, vision
from scanner.rules import decide

MANIFEST = Path('/home/ubuntu/btc-scanner-four-repair-2026-12-06/original-manifest-private.json')


def original_pack(app):
    if not MANIFEST.exists():
        pytest.skip('private original pack is not present')
    record = next(r for r in json.loads(MANIFEST.read_text()) if r['appId'] == app)
    files = []
    for f in record['files']:
        path = Path(f['path'])
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == f['sha256']
        files.append((path.name, data))
    return record, files


@pytest.fixture(autouse=True)
def no_providers(monkeypatch):
    monkeypatch.setattr(llm, 'enabled', lambda: True)
    monkeypatch.setattr(vision, 'enabled', lambda: True)
    def forbidden(*args, **kwargs):
        pytest.fail('complete native originals must never need optional provider calls')
    monkeypatch.setattr(llm, 'extract', forbidden)
    monkeypatch.setattr(vision, 'read_files', forbidden)


@pytest.mark.parametrize('app,expected,last4,total', [
    (36357055, [0, 0, 0, 0], '2252', 0),
    (36507056, [0, 0, 11, 1], '1671', 12),
])
@pytest.mark.parametrize('enclosure_ocr', [False, True])
def test_original_full_packs_are_native_complete_not_provider_dependent(monkeypatch, app, expected, last4, total, enclosure_ocr):
    record, files = original_pack(app)
    # Empty-text enclosure is deliberately not used for financial evidence.
    monkeypatch.setattr(service, 'OCR', (lambda data: 'unrelated enclosure image') if enclosure_ocr else None)
    checkpoints = []
    result = service.run_scan(files, str(app), business_name=record['businessName'], dba=record.get('dba', ''),
                              owner_name=record.get('ownerName', ''), today=dt.date(2026, 12, 7),
                              test=True, progress=checkpoints.append)
    assert result['status'] == 'PASS' and result['outcome'] == 'PASS'
    assert result['months_missing'] == []
    assert result['negative_days_complete'] and result['negative_days_total'] == total
    assert list(result['negative_days_by_month'].values()) == expected
    assert len(checkpoints) == 4 and checkpoints[-1]['status'] == 'REVIEW'
    assert all(row['financial_reconciled'] and row['activity_verified'] for row in result['months'])
    assert len(result['months']) == (8 if app == 36357055 else 4)
    if app == 36357055:
        assert result['account_selection']['account_last4'] == last4
        assert result['account_selection']['other_accounts'] == ['2245']
        secondary = sorted((r for r in result['months'] if r['account_last4'] == '2245'), key=lambda r: r['month'])
        assert [r['negative_days'] for r in secondary] == [0, 0, 0, 3]
        assert result['avg_monthly_deposits'] == 22713.39
    else:
        assert result['avg_monthly_deposits'] == 36443.53
        assert any('repeated daily dates independently resolved' in n for r in result['months'] for n in r['notes'])
    # Reading/integration leaves all original bytes unchanged.
    original_pack(app)
