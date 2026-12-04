"""Spaced debit headings must not send readable native packs to AI review."""
import datetime as dt
from pathlib import Path

import pytest

from scanner import extract, llm, vision
from scanner.service import run_scan

FIXTURES = Path(__file__).parent.parent / 'fixtures'


@pytest.mark.parametrize('heading', [
    'ATM & DEBIT CARD WITHDRAWALS / ELECTRONIC WITHDRAWALS',
    'ATM  &     DEBIT     CARD             WITHDRAWALS /          ELECTRONIC             WITHDRAWALS',
    'ATM & DEBIT CARD WITHDRAWALS /\nELECTRONIC WITHDRAWALS',
    'Page 2 of 2\nELECTRONIC             WITHDRAWALS',
])
def test_withdrawal_heading_does_not_leave_credit_section_active(heading):
    text = f'''DEPOSITS AND ADDITIONS
07/01 Customer payment 8000.00
{heading}
07/02 Card payment -7000.00
'''
    txns = extract.parse_transactions(text, dt.date(2026, 7, 1), dt.date(2026, 7, 31), 11000)
    assert [t[1] for t in txns] == [8000, -7000]
    assert [t[3] for t in txns] == ['credit', 'debit']


@pytest.mark.parametrize('balance', ['', ' 900.00'])
def test_explicit_minus_not_changed_to_positive_by_prior_credit_heading(balance):
    txns = extract.parse_transactions(
        'DEPOSITS AND ADDITIONS\n07/01 Returned credit -100.00' + balance,
        dt.date(2026, 7, 1), dt.date(2026, 7, 31), None)
    assert txns[0][1] == -100


@pytest.mark.parametrize('fixture', ['pass_combined', 'pass_chase', 'pass_bofa'])
def test_proven_native_pack_skips_ai_even_when_enabled(monkeypatch, fixture):
    monkeypatch.setattr(llm, 'enabled', lambda: True)
    monkeypatch.setattr(vision, 'enabled', lambda: True)

    def forbidden(*args, **kwargs):
        pytest.fail('reconciled native pack must not call either AI reader')

    monkeypatch.setattr(llm, 'extract', forbidden)
    monkeypatch.setattr(vision, 'read_files', forbidden)
    files = [(p.name, p.read_bytes()) for p in sorted((FIXTURES / fixture).glob('*.pdf'))]
    r = run_scan(files, 'BTC-Test-combined-recovery', business_name='BTC Test LLC',
                 today=dt.date(2026, 12, 4), test=True)
    assert r['status'] == 'PASS' and r['next_screen'] == 'pass' and r['is_test']
    assert r['negative_days_complete'] and r['negative_days_total'] == 0
    assert r['ai_usage'] is None
    assert all(m['confidence'] >= .9 for m in r['months'])
    assert r['peak_rss_mb'] < 350


def test_combined_transaction_signs_and_every_posting_balance_tie_to_the_cent():
    pdf = FIXTURES / 'pass_combined' / 'combined.pdf'
    pages, _ = extract.read_pdf_pages(pdf.name, pdf.read_bytes(), [30])
    statements = extract.split_statements(pages)
    expected = {
        7: (1980001, 1702800, 19, 18),
        8: (2139997, 1840399, 17, 17),
        9: (1759998, 1513598, 17, 21),
        10: (2310001, 1986602, 19, 19),
    }
    assert len(statements) == 4
    for st in statements:
        credit_cents, debit_cents, credit_count, debit_count = expected[st.start.month]
        begin, end = extract.parse_summary_balances(st.text)
        txns = extract.parse_transactions(st.layout, st.start, st.end, begin)
        credits = [t for t in txns if t[1] > 0]
        debits = [t for t in txns if t[1] < 0]
        assert (len(credits), len(debits)) == (credit_count, debit_count)
        assert sum(extract.cents(t[1]) for t in credits) == credit_cents
        assert -sum(extract.cents(t[1]) for t in debits) == debit_cents
        assert extract.cents(extract.summary_deposits(st.text)) == credit_cents
        assert extract.cents(begin) + credit_cents - debit_cents == extract.cents(end)
        daily = extract.parse_daily_table(st.text, st.start, st.end)
        net_by_day = {}
        for date, amount, *_ in txns:
            net_by_day[date] = net_by_day.get(date, 0) + extract.cents(amount)
        running = extract.cents(begin)
        for date, net in sorted(net_by_day.items()):
            running += net
            assert extract.cents(daily[date]) == running
        assert running == extract.cents(end)
        result = extract.analyze_statement(st, ['BTC Test LLC'])
        assert extract._reader_strong(result)
        assert result.deposit_count == credit_count
        assert result.negative_days_complete and result.negative_days == 0
