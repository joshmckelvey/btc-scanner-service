"""Invented summary tables only; no applicant PDF, text or financial data."""
import datetime as dt

import pytest

from scanner import extract, llm, vision
from scanner.rules import decide


@pytest.fixture(autouse=True)
def no_external_readers(monkeypatch):
    monkeypatch.setattr(llm, "enabled", lambda: False)
    monkeypatch.setattr(vision, "enabled", lambda: False)


def summary(ending="100.00", extra="", deposits=True, start="07/31/26", end="08/31/26"):
    deposit_row = "Deposits                         2          1,000.00+\n" if deposits else ""
    # Credit components = 9,000; debit components = 9,000; ending = beginning.
    automatic = "7,500.00+" if deposits else "8,500.00+"
    return f'''SYNTHETIC BANK
Business Checking SUMMARY
Category                    Number             Amount
Balance Forward From {start}                 100.00
{deposit_row}Debits                           3          1,000.00
Automatic Teller Withdrawals     1            500.00
Automatic Withdrawals           20          5,500.00
Automatic Deposits              10          {automatic}
Card Activity                   15          2,000.00
Miscellaneous Credits            4            500.00+
{extra}Ending Balance On {end}                    {ending}
CHECKS AND OTHER DEBITS
'''


def statement(text):
    dates = extract.find_periods(text)
    assert len(dates) == 1
    start, end, _ = dates[0]
    return extract.Statement("synthetic-category.pdf", start, end, text, layout=text)


def test_overview_balance_is_not_period_deposits():
    assert extract.summary_deposits("Your Total Deposits = 103.00 And Your Total Loans = .00") is None
    assert extract.summary_deposits("Your Total Deposits = 103.00 And Your Total Loans = .00\nTotal Deposits $9,000.00") == 9000


@pytest.mark.parametrize("deposits", [True, False])
def test_disjoint_summary_components_not_overview_balance_or_transaction_sum(deposits):
    text = "Your Total Deposits = 100.00 And Your Total Loans = .00\n" + summary(deposits=deposits)
    text += "ALL CREDIT ACTIVITY\n08/03 Synthetic duplicate reading 99999.00\n"
    result = extract.analyze_statement(statement(text), [])
    assert result.gross_deposits == 9000
    assert result.financial_reconciled is True and result.confidence == .99
    assert not result.negative_days_complete and result.negative_days is None


@pytest.mark.parametrize("start,end,expected", [
    ("07/31/26", "08/31/26", ("2026-08-01", "2026-08-31")),
    ("09/30/26", "10/30/26", ("2026-10-01", "2026-10-30")),
    ("12/31/26", "01/29/27", ("2027-01-01", "2027-01-29")),
])
def test_previous_balance_date_is_not_day_one_and_end_is_not_inferred(start, end, expected):
    st = statement(summary(start=start, end=end))
    assert (st.start.isoformat(), st.end.isoformat()) == expected


@pytest.mark.parametrize("text", [
    summary(ending="100.01"),
    summary(extra="Unknown credits                   1            100.00+\n"),
    summary(extra="Miscellaneous Credits             1            500.00+\n"),
    summary(extra="UNREADABLE SUMMARY ROW\n"),
])
def test_cent_mismatch_duplicate_unknown_or_unreadable_summary_cannot_reconcile(text):
    result = extract.analyze_statement(statement(text), [])
    assert result.financial_reconciled is False
    assert not result.negative_days_complete


def test_number_column_is_not_money_and_negative_balances_keep_their_sign():
    text = summary().replace("100.00\nDeposits", "-100.00\nDeposits").replace("08/31/26                    100.00", "08/31/26                    100.00-")
    result = extract.category_summary(text)
    assert result["beginning"] == result["ending"] == -100
    assert result["deposits"] == 9000 and result["reconciled"]


def test_sparse_daily_summary_never_fills_unknown_days():
    text = summary() + "DAILY BALANCE SUMMARY\n08/01/26 100.00 08/10/26 50.00- 08/31/26 100.00\n"
    result = extract.analyze_statement(statement(text), [])
    assert result.financial_reconciled and result.gross_deposits == 9000
    assert result.negative_days == 1 and result.negative_days_complete is False
    assert decide([result], dt.date(2026, 12, 5), []).status != "PASS"


def test_every_calendar_date_and_matching_ending_can_prove_daily_count():
    text = summary() + "DAILY BALANCE SUMMARY\n"
    text += "\n".join(f"08/{day:02d}/26 {'50.00-' if day <= 10 else '100.00'}" for day in range(1, 32))
    result = extract.analyze_statement(statement(text), [])
    assert result.financial_reconciled is True
    assert result.negative_days == 10 and result.negative_days_complete


@pytest.mark.parametrize("tail", ["08/31/26 99.99", "08/01/26 20.00-", "09/01/26 100.00"])
def test_conflicting_or_outside_daily_evidence_cannot_prove_count(tail):
    text = summary() + "DAILY BALANCE SUMMARY\n"
    text += "\n".join(f"08/{day:02d}/26 100.00" for day in range(1, 32))
    text += "\n" + tail
    result = extract.analyze_statement(statement(text), [])
    assert not result.negative_days_complete


@pytest.mark.parametrize("full_daily", [False, True])
def test_synthetic_category_pdf_pack_preserves_proven_pass_only_with_full_balances(full_daily):
    import calendar
    import pymupdf
    from scanner.service import run_scan

    files = []
    for month in range(8, 12):
        year = 2026
        previous = dt.date(year, month, 1) - dt.timedelta(days=1)
        end = dt.date(year, month, calendar.monthrange(year, month)[1])
        text = "SYNTHETIC BANK\nBusiness Checking\nSYNTHETIC HOLDER LLC\nAccount Number: 000001234\n"
        text += summary(start=previous.strftime("%m/%d/%y"), end=end.strftime("%m/%d/%y"))
        text += "DAILY BALANCE SUMMARY\n"
        days = range(1, end.day + 1) if full_daily else [1, end.day]
        text += "\n".join(f"{month:02d}/{day:02d}/26 100.00" for day in days)
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((36, 36), text, fontname="cour", fontsize=7)
            files.append((f"synthetic-{month}.pdf", doc.tobytes()))
    result = run_scan(files, business_name="SYNTHETIC HOLDER LLC", today=dt.date(2026, 12, 6), test=True)
    assert result["avg_monthly_deposits"] == 9000
    assert len(result["months"]) == 4
    assert all(row["financial_reconciled"] is True for row in result["months"])
    if full_daily:
        assert result["status"] == "PASS"
        assert result["negative_days_total"] == 0
        assert result["negative_days_by_month"] == {f"2026-{month:02d}": 0 for month in range(8, 12)}
    else:
        assert result["status"] == "REVIEW"
        assert result["negative_days_total"] is None
        assert result["negative_days_by_month"] == {f"2026-{month:02d}": None for month in range(8, 12)}
