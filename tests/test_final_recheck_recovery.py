"""Invented facts only; no customer files, network or external readers."""
import datetime as dt
from dataclasses import replace
import pytest
from scanner import extract
from scanner.rules import MonthResult, decide
from scanner.service import _month_span
from test_category_summary_recovery import summary, statement

TODAY = dt.date(2026, 12, 6)
CATEGORY = "printed category credits/debits/net reconcile to the cent"
COVERAGE = "daily balances incomplete/unknown; negative-day coverage unverified"

def pack():
    return [MonthResult(month=f"2026-{month:02d}", gross_deposits=9000, negative_days=0,
        negative_days_complete=True, confidence=.99, bank="Synthetic Bank", last4="1234",
        holder_text_match="yes", account_type="business", period_start=f"2026-{month:02d}-01",
        period_end=f"2026-{month:02d}-{30 if month in [9,11] else 31}", source_file=f"{month}.pdf",
        financial_reconciled=True) for month in [8,9,10,11]]

@pytest.mark.parametrize("reverse", [False, True])
def test_unreadable_ocr_identity_cannot_poison_readable_financials(reverse):
    rows = pack()
    weak = replace(rows[0], confidence=.55, bank="123 SYNTHETIC CHASE DR", last4="",
                   gross_deposits=8999.98, financial_reconciled=None, notes=["read by OCR"])
    if reverse:
        native = rows.pop(0); rows.insert(0, weak); extract._merge_record(rows, native)
    else:
        extract._merge_record(rows, weak)
    result = decide(rows, TODAY, [])
    assert result.status == "PASS" and result.detail["avg_monthly_deposits"] == 9000
    assert "conflicting_months" not in result.detail

def test_readable_second_account_remains_review():
    rows = pack()
    extract._merge_record(rows, replace(rows[0], confidence=.6, last4="5678"))
    assert decide(rows, TODAY, []).detail["conflicting_months"] == ["2026-08"]

@pytest.mark.parametrize("change,conflict", [({},False), ({"source_file":"different.pdf"},True),
    ({"financial_reconciled":True},True), ({"period_end":"2026-08-30"},True),
    ({"last4":"5678"},True), ({"period_start":"2026-07-30"},True)])
def test_only_explicit_native_category_boundary_can_supersede_previous_close_error(change, conflict):
    rows = pack(); rows[0].notes = [CATEGORY]
    weak = replace(rows[0], period_start="2026-07-31", gross_deposits=1, confidence=.6,
                   financial_reconciled=False, notes=["read by AI reader"])
    extract._merge_record(rows, replace(weak, **change))
    result = decide(rows, TODAY, [])
    assert ("conflicting_months" in result.detail) == conflict
    assert result.status == ("REVIEW" if conflict else "PASS")

@pytest.mark.parametrize("count", [0,10,11])
def test_printed_negative_lower_bound_proves_failure_not_approval(count):
    rows = pack(); rows[2] = replace(rows[2], negative_days=count, negative_days_complete=False,
                                    negative_days_verified_minimum=count, notes=[CATEGORY, COVERAGE])
    result = decide(rows, TODAY, [])
    assert result.status == ("FAIL" if count > 10 else "REVIEW")
    assert result.detail["negative_days_total"] is None
    assert result.detail["negative_days_complete"] is False

@pytest.mark.parametrize("change", [{"notes":[CATEGORY,"read by AI reader"]},
    {"notes":[CATEGORY,"read by OCR"]}, {"notes":[]}, {"confidence":.6},
    {"financial_reconciled":False}, {"negative_days_verified_minimum":True},
    {"negative_days_verified_minimum":32}, {"negative_days_verified_minimum":12}])
def test_unverified_or_invalid_minimum_never_proves_failure(change):
    rows = pack()
    fields = dict(negative_days=11, negative_days_complete=False,
                  negative_days_verified_minimum=11, notes=[CATEGORY,COVERAGE])
    fields.update(change); rows[2] = replace(rows[2], **fields)
    assert decide(rows, TODAY, []).status == "REVIEW"

@pytest.mark.parametrize("ocr", [False,True])
def test_native_sparse_daily_parser_attests_only_printed_unique_dates(ocr):
    text = summary() + "DAILY BALANCE SUMMARY\n"
    text += "\n".join(f"08/{day:02d}/26 50.00 -" for day in range(1,12))
    text += "\n08/01/26 50.00-\n08/31/26 100.00\n"
    st = statement(text); st.ocr = ocr
    row = extract.analyze_statement(st, [])
    assert row.negative_days == 11 and row.negative_days_complete is False
    assert row.negative_days_verified_minimum == (None if ocr else 11)
    rows = pack(); rows[0] = replace(row, account_type="business", holder_text_match="yes")
    assert decide(rows, TODAY, []).status == ("REVIEW" if ocr else "FAIL")

@pytest.mark.parametrize("tail", ["08/01/26 50.00--", "08/01/26 -50.00-", "08/01/26 50.00-+", "08/01/26 51.00-"])
def test_invalid_or_conflicting_daily_signs_never_attest(tail):
    text = summary() + "DAILY BALANCE SUMMARY\n"
    text += "\n".join(f"08/{day:02d}/26 50.00-" for day in range(1,12)) + "\n" + tail
    row = extract.analyze_statement(statement(text), [])
    assert row.negative_days_verified_minimum is None and row.negative_days is None

def test_month_span_has_one_year():
    assert _month_span(["2026-08","2026-09","2026-10"]) == "August-October 2026"
    assert _month_span(["2026-08","2026-09"]) == "August and September 2026"
