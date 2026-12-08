"""Bounded, fictional proof regressions; no providers or applicant-file writes.

Intentionally failing on the frozen svc2.6.0 baseline: compact printed period
ranges, compact dated EOD rows (including adversarial omission), and an explicit
Date/Amount/Description counted ledger. Runtime fixes belong to the parent task.
"""
import datetime as dt
import importlib.util
from pathlib import Path
import socket
import urllib.request

import pytest

from scanner.rules import decide


# tests/ is not a package. Load only the established fictional fixture helpers.
_spec = importlib.util.spec_from_file_location(
    "_financial_hardening_fictional_helpers",
    Path(__file__).with_name("test_verified_evidence.py"),
)
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
fixture = _helpers.fixture
ledger_fixture = _helpers.ledger_fixture
quote = _helpers.quote
verify = _helpers.verify


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("network forbidden in fictional financial proof tests")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)


def _replace_period(data, pages, printed):
    statement = data["statements"][0]
    original = statement["period_quote"]["text"]
    pages[1] = pages[1].replace(original, printed)
    statement["period_quote"] = quote(1, printed)


def _assert_july_proof(data, pages, *, negative_days, beginning, ending, credits,
                       reconciliation, row_proof):
    rows, reasons = verify(data, pages)
    assert reasons == [], reasons
    assert len(rows) == 1
    row = rows[0]
    assert (row.month, row.period_start, row.period_end) == (
        "2026-07", "2026-07-01", "2026-07-31"
    )
    assert (row.bank, row.last4, row.account_type, row.holder_text_match) == (
        "Fictional Bank", "1234", "business", "yes"
    )
    assert (row.gross_deposits, row.beginning_balance, row.ending_balance) == (
        credits, beginning, ending
    )
    assert row.negative_days == negative_days
    assert row.negative_days_complete is True
    assert row.financial_reconciled is True and row.activity_verified is True
    assert row.incomplete is False and row.native_periods_complete is False
    assert row.confidence >= 0.9
    assert reconciliation in row.notes
    assert row_proof in row.notes
    assert (
        "EOD coverage verified: 2026-07-01 through 2026-07-31; 31 days; "
        "ending ties exactly in cents"
    ) in row.notes
    return row


def _assert_rejected(data, pages):
    rows, reasons = verify(data, pages)
    assert rows == [], "unverified original financial evidence must not certify"
    assert reasons, "rejection must retain a sanitized review reason"
    assert all("Fictional" not in reason and "pdf" not in reason for reason in reasons)


@pytest.mark.parametrize("printed", [
    "Statement Period July1-31,2026",
    "Statement Period July 1-31, 2026",
])
def test_compact_printed_same_month_range_verifies_exact_period(printed):
    data, pages = fixture()
    _replace_period(data, pages, printed)
    _assert_july_proof(
        data, pages, negative_days=0, beginning=100, ending=200, credits=10000,
        reconciliation="printed summary reconciles exactly in cents: 10000 + 1000000 - 990000 = 20000",
        row_proof="all 31 printed daily rows verified on physical pages 1",
    )


@pytest.mark.parametrize("printed", [
    "Statement Period July1,2026",  # No actual printed end date.
    "Statement Period July1-30,2026",  # Not the claimed end date.
    "Statement Period July31-1,2026",  # Reversed printed endpoints.
])
def test_compact_period_must_not_invent_missing_or_mismatched_endpoints(printed):
    data, pages = fixture()
    _replace_period(data, pages, printed)
    _assert_rejected(data, pages)


def _sparse_signed_daily(*, compact_negative=False, omit_negative=False,
                         printed_carry=True):
    # July 2 through July 19 inclusive: exactly 18 negative EODs. The $0.01
    # fee remains in the reconciled withdrawals and ending balance.
    balances = {
        dt.date(2026, 7, 1): 199.99,
        dt.date(2026, 7, 2): -0.01,
        dt.date(2026, 7, 20): 199.99,
    }
    data, pages = fixture(credits=10000, debits=9900.01, balances=balances)
    statement = data["statements"][0]
    if compact_negative:
        original, printed = "07/02 ($0.01)", "July2 ($0.01)"
        pages[1] = pages[1].replace(original, printed)
        statement["daily_balances"][1]["quote"] = printed
    # This is a supported, real end-of-day heading rather than a made-up label.
    pages[1] = pages[1].replace("Daily Ending Balances", "Daily End-of-Day Balances")
    if printed_carry:
        convention = "Balances remain unchanged on dates not listed."
        pages[1] += convention + "\n"
        statement["balance_evidence"].update(
            carry_forward_text=convention, carry_forward_page=1
        )
    if omit_negative:
        statement["daily_balances"].pop(1)
    return data, pages


def _assert_signed_daily_proof(data, pages):
    row = _assert_july_proof(
        data, pages, negative_days=18, beginning=100, ending=199.99, credits=10000,
        reconciliation="printed summary reconciles exactly in cents: 10000 + 1000000 - 990001 = 19999",
        row_proof="all 3 printed daily rows verified on physical pages 1",
    )
    assert "omitted dates use a same-page bank-printed carry-forward convention" in row.notes


def test_compact_daily_negative_and_one_cent_fee_are_verified():
    _assert_signed_daily_proof(*_sparse_signed_daily(compact_negative=True))


def test_unextracted_compact_negative_daily_row_blocks_certification():
    # The original table still contains July2 ($0.01). Claiming two extracted
    # favorable rows plus carry-forward must not turn 18 negative EODs into 0.
    data, pages = _sparse_signed_daily(compact_negative=True, omit_negative=True)
    _assert_rejected(data, pages)


@pytest.mark.parametrize("unknown_row", ["Jul_2 ($0.01)", "2-Jul ($0.01)", "July2 ($0.0l)"])
def test_unknown_original_daily_financial_row_cannot_disappear(unknown_row):
    data, pages = _sparse_signed_daily(compact_negative=True, omit_negative=True)
    pages[1] = pages[1].replace("July2 ($0.01)", unknown_row)
    _assert_rejected(data, pages)


def test_three_month_compact_negative_omissions_cannot_produce_false_pass():
    rows, rejected_sources = [], 0
    for month, last_day in ((7, 31), (8, 31), (9, 30)):
        balances = {
            dt.date(2026, month, 1): 199.99,
            dt.date(2026, month, 2): -0.01,
            dt.date(2026, month, 20): 199.99,
        }
        data, pages = fixture(
            start=f"2026-{month:02d}-01", end=f"2026-{month:02d}-{last_day}",
            credits=10000, debits=9900.01, balances=balances,
        )
        statement = data["statements"][0]
        compact_date = f"{dt.date(2026, month, 2):%B}2"
        pages[1] = pages[1].replace(
            f"{month:02d}/02 ($0.01)", f"{compact_date} ($0.01)"
        )
        convention = "Balances remain unchanged on dates not listed."
        pages[1] += convention + "\n"
        statement["balance_evidence"].update(
            carry_forward_text=convention, carry_forward_page=1
        )
        statement["daily_balances"].pop(1)
        verified, reasons = verify(data, pages)
        rejected_sources += int(not verified and bool(reasons))
        rows.extend(verified)
    decision = decide(rows, dt.date(2026, 10, 10), ["Fictional Example LLC"])
    assert decision.outcome == "REVIEW", decision.detail
    assert rejected_sources == 3 and rows == []


def test_supported_daily_carry_preserves_eighteen_negatives_and_fee_cents():
    _assert_signed_daily_proof(*_sparse_signed_daily())


def test_sparse_daily_still_needs_actual_printed_carry_convention():
    _assert_rejected(*_sparse_signed_daily(printed_carry=False))


def test_daily_negative_quote_cannot_authenticate_positive_value():
    data, pages = _sparse_signed_daily()
    data["statements"][0]["daily_balances"][1]["balance"] = 0.01
    _assert_rejected(data, pages)


def _amount_before_description_ledger():
    data, pages = ledger_fixture()
    statement = data["statements"][0]
    for heading in ("Deposits and additions", "Withdrawals and debits"):
        pages[1] = pages[1].replace(
            heading + "\n", heading + "\nDate Amount Description\n"
        )
    for row in statement["transaction_rows"]:
        original = row["quote"]
        date, rest = original.split(" ", 1)
        description, amount = rest.rsplit(" ", 1)
        printed = f"{date} {amount} {description}"
        pages[1] = pages[1].replace(original, printed)
        row["quote"] = printed
    return data, pages


def test_counted_ledger_date_amount_description_layout_proves_exact_eod():
    data, pages = _amount_before_description_ledger()
    # Actual printed counts (2 credits, 2 debits), direction section quotes,
    # all four exact row occurrences, and exact cents remain mandatory.
    _assert_july_proof(
        data, pages, negative_days=1, beginning=100, ending=90, credits=10000,
        reconciliation="printed summary reconciles exactly in cents: 10000 + 1000000 - 1001000 = 9000",
        row_proof="all 4 printed-count transaction rows verified on physical pages 1",
    )


def test_alternate_ledger_without_actual_printed_counts_stays_review():
    data, pages = _amount_before_description_ledger()
    pages[1] = pages[1].replace("Credit count: 2\n", "").replace("Debit count: 2\n", "")
    _assert_rejected(data, pages)


def test_alternate_ledger_omitted_actual_transaction_stays_review():
    data, pages = _amount_before_description_ledger()
    data["statements"][0]["transaction_rows"].pop(2)
    _assert_rejected(data, pages)


def test_alternate_ledger_ambiguous_two_amount_row_stays_review():
    data, pages = _amount_before_description_ledger()
    row = data["statements"][0]["transaction_rows"][0]
    original = row["quote"]
    row["quote"] += " $1.00"
    pages[1] = pages[1].replace(original, row["quote"])
    _assert_rejected(data, pages)


def test_amount_before_description_requires_actual_column_header_in_each_section():
    data, pages = _amount_before_description_ledger()
    pages[1] = pages[1].replace("Withdrawals and debits\nDate Amount Description\n", "Withdrawals and debits\n")
    _assert_rejected(data, pages)


@pytest.mark.parametrize("printed", [
    "07/02 Fictional $6,000.00 sales",  # Not immediately after the date.
    "07/02 $6,000.00 Fictional sales 07/03",  # Ambiguous second date.
    "07/02 -$6,000.00 Fictional sales",  # Negative credit stays negative.
])
def test_alternate_ledger_preserves_position_date_and_credit_sign_guards(printed):
    data, pages = _amount_before_description_ledger()
    row = data["statements"][0]["transaction_rows"][0]
    pages[1] = pages[1].replace(row["quote"], printed)
    row["quote"] = printed
    if "-$" in printed:
        row["amount"] = -6000
    _assert_rejected(data, pages)


@pytest.mark.parametrize("negative_days,expected", [(15, "PASS"), (16, "DNQ_NEG_DAYS")])
def test_printed_daily_qualification_boundary_is_unchanged(negative_days, expected):
    rows = []
    for month, last_day in ((7, 31), (8, 31), (9, 30)):
        balances = {
            dt.date(2026, month, day): (-0.01 if day <= negative_days else 200)
            for day in range(1, last_day + 1)
        }
        data, pages = fixture(
            start=f"2026-{month:02d}-01", end=f"2026-{month:02d}-{last_day}",
            balances=balances,
        )
        verified, reasons = verify(data, pages)
        assert reasons == [] and len(verified) == 1
        assert verified[0].negative_days == negative_days
        rows.extend(verified)
    decision = decide(rows, dt.date(2026, 10, 10), ["Fictional Example LLC"])
    assert decision.outcome == expected
    assert decision.detail["months_missing"] == ["2026-06"]
    assert decision.detail["negative_days_average"] == negative_days
    assert decision.detail["avg_monthly_deposits"] == 10000
