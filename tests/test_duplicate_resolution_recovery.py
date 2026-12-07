"""Synthetic month facts only: no customer documents, provider, API or DB access."""
import calendar
import datetime as dt
from dataclasses import replace

import pytest

from scanner import extract, llm, vision
from scanner.rules import MonthResult, decide, required_months, resolve_months
from scanner.service import next_screen, run_scan

TODAY = dt.date(2026, 12, 6)


@pytest.fixture(autouse=True)
def no_external_readers(monkeypatch):
    monkeypatch.setattr(llm, "enabled", lambda: False)
    monkeypatch.setattr(vision, "enabled", lambda: False)


def record(month="2026-08", **changes):
    year, number = map(int, month.split("-"))
    defaults = dict(month=month, gross_deposits=9000.0, negative_days=0,
                    negative_days_complete=True, confidence=.99, bank="Synthetic Bank",
                    last4="1234", holder_text_match="yes", account_type="business",
                    period_start=f"{month}-01",
                    period_end=f"{month}-{calendar.monthrange(year, number)[1]}",
                    source_file=f"{month}.pdf", financial_reconciled=True)
    defaults.update(changes)
    return MonthResult(**defaults)


def pack(**changes):
    return [record(month, **changes) for month in required_months(TODAY)]


@pytest.mark.parametrize("counts", [[3, 3, 3, 3], [9, 10, 10, 10], [0, 0, 11, 0], [4, 6, 8, 11]])
def test_average_below_ten_allows_individual_month_over_ten(counts):
    rows = [replace(r, negative_days=n) for r, n in zip(pack(), counts)]
    result = decide(rows, TODAY, [])
    assert result.status == "PASS"
    assert result.detail["negative_days_total"] == sum(counts)
    assert list(result.detail["negative_days_by_month"].values()) == counts


@pytest.mark.parametrize("index", range(4))
def test_average_over_fifteen_fails(index):
    rows = pack(negative_days=15)
    rows[index].negative_days = 16
    result = decide(rows, TODAY, [])
    assert result.outcome == "DNQ_NEG_DAYS"
    assert result.detail["negative_days_by_month"][rows[index].month] == 16
    screen, message = next_screen(result)
    assert screen == "negative_days"
    assert "average of more than 15" in message and "no more than 15" in message
    assert "each month" not in message


def test_unknown_month_not_zero_filled_even_when_known_total_exceeds_ten():
    rows = pack(negative_days=10)
    rows[1] = replace(rows[1], negative_days=None, negative_days_complete=False)
    result = decide(rows, TODAY, [])
    assert result.status == "REVIEW"
    assert result.detail["negative_days_total"] is None
    assert result.detail["negative_days_known_total"] == 30
    assert result.detail["negative_days_by_month"][rows[1].month] is None


def test_per_month_policy_preserves_business_and_revenue_gates():
    assert decide(pack(gross_deposits=4999), TODAY, []).outcome == "DNQ_LOW_REV"
    assert decide(pack(gross_deposits=5000, negative_days=9), TODAY, []).status == "PASS"
    assert decide(pack(account_type="personal", holder_text_match="no"), TODAY, []).outcome == "DNQ_PERSONAL_BANK"
    assert decide(pack(account_type="unclear"), TODAY, []).status == "REVIEW"


def test_synthetic_service_result_retains_monthly_metrics(monkeypatch):
    rows = pack(negative_days=9)
    monkeypatch.setattr("scanner.service.scan_files", lambda *args: (rows, [], 0, True, None))
    result = run_scan([], today=TODAY, test=True)
    assert result["status"] == "PASS" and result["is_test"]
    assert result["negative_days_total"] == 36
    assert result["avg_monthly_deposits"] == 9000


@pytest.mark.parametrize("changes", [
    {"last4": "5678"},
    {"bank": "Other Synthetic Bank"},
    {"period_start": "2026-08-02"},
    {"period_end": "2026-08-30"},
    {"gross_deposits": 9000.02},
    {"negative_days": 1},
    {"account_type": "personal"},
])
def test_genuine_account_period_or_verified_financial_conflicts_stay_review(changes):
    rows = pack()
    duplicate = replace(rows[0], **changes, notes=[])
    resolved, conflicts = resolve_months(rows + [duplicate])
    assert conflicts == [rows[0].month]
    assert rows[0].month not in resolved
    result = decide(rows + [duplicate], TODAY, [])
    assert result.status == "REVIEW"
    assert result.detail["avg_monthly_deposits"] is None


@pytest.mark.parametrize("reverse", [False, True])
def test_failed_ai_does_not_override_exact_cent_reconciled_native_source(reverse):
    rows = pack()
    duplicate = replace(rows[0], gross_deposits=1.0, negative_days=None,
                        negative_days_complete=False, confidence=.6,
                        financial_reconciled=False, notes=["read by AI reader"])
    if reverse:
        native = rows.pop(0)
        rows.insert(0, duplicate)
        extract._merge_record(rows, native)
    else:
        extract._merge_record(rows, duplicate)
    result = decide(rows, TODAY, [])
    assert result.status == "PASS"
    assert result.detail["avg_monthly_deposits"] == 9000


@pytest.mark.parametrize("changes", [
    {"source_file": "independent-upload.pdf"},
    {"period_start": "2026-08-02"},
    {"last4": "5678"},
    {"financial_reconciled": True},
])
def test_failed_reader_recovery_never_hides_independent_valid_or_identity_conflicts(changes):
    rows = pack()
    duplicate = replace(rows[0], gross_deposits=1.0, negative_days=None,
                        negative_days_complete=False, confidence=.6,
                        financial_reconciled=False, notes=["read by AI reader"])
    duplicate = replace(duplicate, **changes)
    extract._merge_record(rows, duplicate)
    result = decide(rows, TODAY, [])
    assert result.status == "REVIEW"


def test_identical_read_of_same_account_period_is_not_double_counted():
    rows = pack()
    duplicate = replace(rows[0], source_file="second-copy.pdf", notes=[])
    extract._merge_record(rows, duplicate)
    result = decide(rows, TODAY, [])
    assert len(rows) == 4 and result.status == "PASS"
    assert result.detail["avg_monthly_deposits"] == 9000


@pytest.mark.parametrize("bank, alias", [
    ("JPMorgan Chase Bank, N.A.", "Chase"),
    ("Wells Fargo Bank, N.A.", "Wells Fargo"),
])
def test_unreadable_same_source_alias_does_not_poison_readable_statement(bank, alias):
    # Concrete repro: null deposits/confidence 0 fallback previously appended a
    # second row and tagged the readable native row as multiple accounts.
    native = record(month="2026-11", bank=bank, confidence=.8,
                    period_start="2026-10-31", negative_days=9,
                    financial_reconciled=None, source_file="synthetic-upload.pdf")
    unreadable = replace(native, bank=alias, gross_deposits=None, confidence=0,
                         negative_days=None, negative_days_complete=False,
                         account_type="unclear", holder_text_match="no",
                         financial_reconciled=False,
                         notes=["read by AI reader", "partial/incomplete AI extraction; manual review required"])
    rows = [native]
    extract._merge_record(rows, unreadable)
    assert rows == [native]
    assert not any(note.startswith("review conflict:") for note in native.notes)
    result = decide(rows, TODAY, [])
    # Do not invent absent months or call this recent one-month upload a PASS.
    assert result.outcome == "MISSING_ITEMS"
    assert "conflicting_months" not in result.detail
    assert result.detail["avg_monthly_deposits"] == 9000
    assert result.detail["negative_days_by_month"] == {"2026-11": 9}


@pytest.mark.parametrize("reverse", [False, True])
def test_matching_usable_bank_aliases_deduplicate_in_rules_and_extractor(reverse):
    rows = pack(bank="JPMorgan Chase Bank, N.A.")
    duplicate = replace(rows[0], bank="Chase", notes=[])
    evidence = [duplicate, *rows] if reverse else [*rows, duplicate]
    result = decide(evidence, TODAY, [])
    assert result.status == "PASS"
    merged = []
    for row in evidence:
        extract._merge_record(merged, row)
    assert len(merged) == 4
    assert decide(merged, TODAY, []).status == "PASS"


@pytest.mark.parametrize("change", [
    {"last4": "5678"},
    {"period_start": "2026-07-31"},
    {"period_end": "2026-08-30"},
    {"gross_deposits": 9500},
    {"negative_days": 1},
    {"account_type": "personal"},
])
def test_bank_alias_does_not_hide_account_period_or_financial_conflicts(change):
    rows = pack(bank="JPMorgan Chase Bank, N.A.")
    duplicate = replace(rows[0], bank="Chase", **change, notes=[])
    extract._merge_record(rows, duplicate)
    result = decide(rows, TODAY, [])
    assert result.status == "REVIEW"
    assert result.detail["conflicting_months"] == ["2026-08"]


def test_two_real_accounts_with_alias_labels_and_unknown_negative_days_stay_review():
    rows = pack(bank="Wells Fargo Bank, N.A.", negative_days=None,
                negative_days_complete=False)
    for row in list(rows):
        extract._merge_record(rows, replace(row, bank="Wells Fargo", last4="5678",
                                          gross_deposits=12000, notes=[]))
    assert len(rows) == 8
    result = decide(rows, TODAY, [])
    assert result.status == "REVIEW"
    assert result.detail["conflicting_months"] == required_months(TODAY)
    assert result.detail["avg_monthly_deposits"] is None
    assert result.detail["negative_days_total"] is None


def test_matching_unknown_balances_are_never_upgraded_by_alias_deduplication():
    rows = pack(bank="Wells Fargo Bank, N.A.", negative_days=None,
                negative_days_complete=False)
    for row in list(rows):
        extract._merge_record(rows, replace(row, bank="Wells Fargo", notes=[]))
    result = decide(rows, TODAY, [])
    assert len(rows) == 4 and result.status == "REVIEW"
    assert result.detail["negative_days_total"] is None


def test_same_last4_different_named_banks_never_fuzzy_match():
    rows = pack(bank="First Synthetic Bank")
    extract._merge_record(rows, replace(rows[0], bank="Second Synthetic Bank", notes=[]))
    assert len(rows) == 5
    assert decide(rows, TODAY, []).status == "REVIEW"


def chunk_statement(bank, page, **changes):
    result = {"period_start": "2026-08-01", "period_end": "2026-08-31",
              "bank": bank, "last4": "1234", "account_names": ["SYNTHETIC HOLDER LLC"],
              "account_type": "business", "source_pages": [page],
              "summary_rows": [{"kind": "total_deposits", "label": "Deposits", "amount": 9000,
                                "source_page": page}], "daily_balances": []}
    result.update(changes)
    return result


def merge_chunks(*statements):
    return vision._merge_groups([([index], {"pages_read": [index], "partial": False,
                                            "statements": [statement]})
                                 for index, statement in enumerate(statements, 1)], False)


def test_vision_chunk_aliases_merge_without_adding_period_totals_twice():
    merged = merge_chunks(chunk_statement("JPMorgan Chase Bank, N.A.", 1),
                          chunk_statement("Chase", 2))
    assert len(merged) == 1 and merged[0]["source_pages"] == [1, 2]
    issues = []
    assert vision._summary(merged[0], issues)[2] == 9000
    assert issues == []


def test_vision_alias_merge_retains_conflicting_printed_totals():
    other = chunk_statement("Chase", 2)
    other["summary_rows"][0]["amount"] = 12000
    merged = merge_chunks(chunk_statement("JPMorgan Chase Bank, N.A.", 1), other)
    assert len(merged) == 1
    issues = []
    vision._summary(merged[0], issues)
    assert "conflicting repeated summary row" in issues
    month = vision._to_months({"statements": merged}, [], "synthetic.pdf")[0]
    assert not month.financial_reconciled and not month.negative_days_complete


@pytest.mark.parametrize("changes", [{"last4": "5678"}, {"bank": "Other Bank"},
                                     {"period_start": "2026-07-31"}])
def test_vision_real_identity_differences_remain_separate(changes):
    second = chunk_statement("Wells Fargo", 2)
    second.update(changes)
    merged = merge_chunks(chunk_statement("Wells Fargo Bank, N.A.", 1), second)
    assert len(merged) == 2


@pytest.mark.parametrize("oldest_missing", [False, True])
def test_service_month_map_is_exact_selected_three_or_four_and_ignores_extras(monkeypatch, oldest_missing):
    selected = pack(bank="JPMorgan Chase Bank, N.A.")
    if oldest_missing:
        selected = selected[1:]
    counts = [0, 5, 10] if oldest_missing else [0, 4, 7, 10]
    selected = [replace(row, negative_days=count) for row, count in zip(selected, counts)]
    rows = list(selected)
    # A non-window month cannot change selected coverage, count sum or average.
    rows.append(record("2026-06", gross_deposits=123, negative_days=20))
    duplicate = replace(selected[-1], bank="Chase", gross_deposits=None,
                        negative_days=None, negative_days_complete=False,
                        financial_reconciled=False, confidence=0,
                        account_type="unclear", holder_text_match="no",
                        notes=["read by AI reader"])
    extract._merge_record(rows, duplicate)
    monkeypatch.setattr("scanner.service.scan_files", lambda *args: (rows, [], 0, True, None))
    result = run_scan([], today=TODAY, test=True)
    expected = {row.month: count for row, count in zip(selected, counts)}
    assert result["status"] == "PASS"
    assert result["negative_days_by_month"] == expected
    assert result["negative_days_complete"] is True
    assert result["negative_days_total"] == sum(expected.values()) > 10
    assert set(result["negative_days_by_month"]) == set(result["months_found"])
    assert all(0 <= count <= 10 for count in result["negative_days_by_month"].values())
    assert result["months_missing"] == required_months(TODAY)[:1] if oldest_missing else not result["months_missing"]
    assert result["avg_monthly_deposits"] == 9000


@pytest.mark.parametrize("reverse", [False, True])
def test_native_reconciliation_recovery_keeps_unknown_negative_days_unknown(reverse):
    rows = pack()
    native = replace(rows[0], negative_days=None, negative_days_complete=False, notes=[])
    failed = replace(native, gross_deposits=1, confidence=.6, financial_reconciled=False,
                     notes=["read by AI reader"])
    rows[0] = failed if reverse else native
    extract._merge_record(rows, native if reverse else failed)
    result = decide(rows, TODAY, [])
    assert result.status == "REVIEW"
    assert "conflicting_months" not in result.detail
    assert result.detail["avg_monthly_deposits"] == 9000
    assert result.detail["negative_days_total"] is None
    assert result.detail["negative_days_by_month"][native.month] is None
