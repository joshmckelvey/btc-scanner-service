"""Fictional running-ledger proofs only; no providers, applicant files, or I/O.

The supported grammar is deliberately explicit: account markers, printed period,
column headings on every ledger page, dated opening/closing balances, and one
complete dated transaction per text line. Unknown/wrapped financial rows fail
closed. Full-cycle proof never manufactures zeroes before a new account opens.
"""
from __future__ import annotations

import copy
import datetime as dt
import re
import socket
import urllib.request

import pymupdf
import pytest

from scanner import verified_backup as reader
from scanner.verified_evidence import parse_running_ledger, verify_source


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("network forbidden in synthetic running ledger tests")
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)
    for key in ("VISION_BUDGET_S", "VISION_TIMEOUT_S", "VISION_GROUP_PAGES",
                "VISION_MAX_CALLS", "VERIFIED_BACKUP_ENABLED"):
        monkeypatch.delenv(key, raising=False)


def q(text, page=1):
    return {"page": page, "text": text}


def fixture():
    header = ["Fictional Bank", "Account Product: Business Checking",
              "Account Holder: Fictional Example LLC", "Account Number: ****1234",
              "Statement Period July 1, 2026 through July 31, 2026"]
    summary = [("beginning_balance", "Beginning balance", 100),
               ("total_deposits", "Total deposits", 10000),
               ("total_withdrawals", "Total withdrawals", 10010),
               ("ending_balance", "Ending balance", 90)]
    ledger = [("2026-07-01", -110, -10, "07/01 Fictional expense -$110.00 -$10.00"),
              ("2026-07-02", 6000, 5990, "07/02 Fictional sales $6,000.00 $5,990.00"),
              ("2026-07-05", 4000, 9990, "07/05 Fictional sales $4,000.00 $9,990.00"),
              ("2026-07-06", -9900, 90, "07/06 Fictional expense -$9,900.00 $90.00")]
    summary_rows = [{"kind": kind, "label": label, "amount": amount,
                     "source_page": 1, "quote": f"{label} ${amount:,.2f}"}
                    for kind, label, amount in summary]
    lines = header + ["Account Summary"] + [row["quote"] for row in summary_rows]
    lines += ["Transaction Details", "Date Description Amount Running Balance",
              "07/01 Beginning Balance $100.00"]
    lines += [row[3] for row in ledger]
    lines += ["07/31 Ending Balance $90.00", "Page 1 of 1"]
    statement = {"period_start": "2026-07-01", "period_end": "2026-07-31",
                 "bank": "Fictional Bank", "bank_quote": q(header[0]),
                 "account_product": "Business Checking", "product_quote": q(header[1]),
                 "account_names": ["Fictional Example LLC"], "holder_quote": q(header[2]),
                 "last4": "1234", "account_quote": q(header[3]), "period_quote": q(header[4]),
                 "source_pages": [1], "summary_rows": summary_rows,
                 "daily_balances": [], "balance_evidence": None,
                 "transaction_rows": [{"date": day, "amount": amount,
                                        "direction": "credit" if amount > 0 else "debit",
                                        "running_balance": balance, "source_page": 1, "quote": line}
                                       for day, amount, balance, line in ledger],
                 "transaction_evidence": {"basis": "printed_running", "all_rows_extracted": True,
                                          "source_pages": [1]}}
    return {"pages_read": [1], "partial": False, "statements": [statement]}, {1: "\n".join(lines) + "\n"}


def verify(data, pages, total=None):
    return verify_source(data, pages, ["Fictional Example LLC"], "fictional-running.pdf",
                         len(pages) if total is None else total)


def reject(data, pages, code=None, total=None):
    rows, reasons = verify(data, pages, total)
    assert rows == [] and reasons
    if code:
        assert any(code in reason for reason in reasons), reasons
    assert all("Fictional" not in reason and "pdf" not in reason for reason in reasons)


def change_row(data, pages, index, printed, **values):
    row = data["statements"][0]["transaction_rows"][index]
    pages[row["source_page"]] = pages[row["source_page"]].replace(row["quote"], printed)
    row.update(quote=printed, **values)


def test_full_signed_running_ledger_without_printed_counts():
    data, pages = fixture()
    rows, reasons = verify(data, pages)
    assert reasons == [] and len(rows) == 1
    row = rows[0]
    assert (row.gross_deposits, row.beginning_balance, row.ending_balance) == (10000, 100, 90)
    assert row.negative_days == 1 and row.negative_days_complete
    assert row.financial_reconciled and row.activity_verified and not row.incomplete
    assert row.period_start == "2026-07-01" and row.period_end == "2026-07-31"
    assert "all 4 printed-running transaction rows verified on physical pages 1" in row.notes
    assert "EOD coverage verified: 2026-07-01 through 2026-07-31; 31 days; ending ties exactly in cents" in row.notes
    # Reader schema accepts these optional fields, without invented count quotes.
    assert reader._group_issue(copy.deepcopy(data), [1], {}) is None


def test_ledger_confidence_and_completeness_claim_cannot_replace_source():
    data, pages = fixture()
    data["statements"][0].update(confidence=1, negative_days=0, complete=True)
    data["statements"][0]["transaction_rows"].pop(0)
    reject(data, pages, "running_rows_omitted")


def test_canceling_omitted_pair_rejected_even_when_remaining_net_and_end_tie():
    data, pages = fixture()
    statement = data["statements"][0]
    pair = "07/06 Fictional adjustment -$5.00 $85.00\n07/06 Fictional reversal $5.00 $90.00\n"
    pages[1] = pages[1].replace("07/31 Ending", pair + "07/31 Ending")
    # The independently printed total includes both sides; all retained running
    # balances and closing still tie despite the two missing AI occurrences.
    for row in statement["summary_rows"]:
        if row["kind"] in ("total_deposits", "total_withdrawals"):
            old = row["quote"]
            row["amount"] += 5
            row["quote"] = f"{row['label']} ${row['amount']:,.2f}"
            pages[1] = pages[1].replace(old, row["quote"])
    reject(data, pages, "running_rows_omitted")


def test_repeated_quote_cannot_stand_for_distinct_occurrences():
    data, pages = fixture()
    data["statements"][0]["transaction_rows"][2] = copy.deepcopy(data["statements"][0]["transaction_rows"][1])
    reject(data, pages, "running_not_unique_printed_row")


def test_extra_identical_quote_cannot_reuse_one_physical_occurrence():
    data, pages = fixture()
    data["statements"][0]["transaction_rows"].append(copy.deepcopy(data["statements"][0]["transaction_rows"][0]))
    reject(data, pages, "running_not_unique_printed_row")


@pytest.mark.parametrize("key,value,code", [
    ("amount", 110, "running_not_unique_printed_row"),
    ("amount", -110.01, "running_not_unique_printed_row"),
    ("direction", "credit", "running_not_unique_printed_row"),
    ("running_balance", 10, "running_not_unique_printed_row"),
    ("date", "2026-07-02", "running_not_unique_printed_row"),
    ("source_page", 2, "quote_page_invalid"),
    ("running_balance", True, "invalid_money"),
    ("running_balance", float("nan"), "invalid_money"),
    ("running_balance", -10.001, "invalid_money"),
])
def test_each_printed_date_sign_amount_page_balance_is_bound(key, value, code):
    data, pages = fixture()
    data["statements"][0]["transaction_rows"][0][key] = value
    reject(data, pages, code)


@pytest.mark.parametrize("printed", [
    "07/01 Fictional expense --$110.00 -$10.00",
    "07/01 Fictional expense +-$110.00 -$10.00",
    "07/01 Fictional expense -$110.0O -$10.00",
    "07/01 Fictional expense -$110.00 -$1O.00",
    "07/01 Fictional expense -$110.00 -$10.00-",
    "07/01 Fictional expense -$110.00 -$10.00 $0.00",
    "07/01 Fictional expense -$110.00",  # No printed running balance.
    "07/01 Fictional expense -$110.00 $10.001",
])
def test_malformed_or_ambiguous_printed_signs_and_balances_rejected(printed):
    data, pages = fixture()
    change_row(data, pages, 0, printed)
    reject(data, pages)


@pytest.mark.parametrize("negative", ["-$110.00", "$-110.00", "$110.00-", "($110.00)", "110.00 -"])
def test_supported_printed_minus_forms_preserve_debit_sign(negative):
    data, pages = fixture()
    change_row(data, pages, 0, f"07/01 Fictional expense {negative} -$10.00")
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1


def test_explicit_positive_sign_is_bound_and_not_inferred_direction():
    data, pages = fixture()
    change_row(data, pages, 1, "07/02 Fictional sales +$6,000.00 $5,990.00")
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1


def test_every_intermediate_running_balance_must_tie_not_just_end():
    data, pages = fixture()
    change_row(data, pages, 1, "07/02 Fictional sales $6,000.00 $5,991.00", running_balance=5991)
    reject(data, pages, "running_balance_mismatch")


def test_sign_cannot_be_inferred_from_balances_when_printed_amount_is_positive():
    data, pages = fixture()
    change_row(data, pages, 0, "07/01 Fictional expense $110.00 -$10.00", amount=110, direction="credit")
    reject(data, pages, "running_balance_mismatch")


def test_summary_credit_and_debit_totals_are_independent_of_net():
    data, pages = fixture()
    for row in data["statements"][0]["summary_rows"]:
        if row["kind"] in ("total_deposits", "total_withdrawals"):
            old = row["quote"]
            row["amount"] += 1
            row["quote"] = f"{row['label']} ${row['amount']:,.2f}"
            pages[1] = pages[1].replace(old, row["quote"])
    reject(data, pages, "running_transaction_sum_mismatch")


@pytest.mark.parametrize("field", ["credit_count", "credit_count_quote"])
def test_fake_counts_do_not_get_ignored_in_running_mode(field):
    data, pages = fixture()
    evidence = data["statements"][0]["transaction_evidence"]
    evidence[field] = 2 if field == "credit_count" else q("Total deposits $10,000.00")
    reject(data, pages)
    assert reader._group_issue(data, [1], {}) == "transaction_count_unquoted"


def test_money_totals_cannot_authenticate_fabricated_transaction_counts():
    data, pages = fixture()
    evidence = data["statements"][0]["transaction_evidence"]
    evidence.update(credit_count=10000, debit_count=10010,
                    credit_count_quote=q("Total deposits $10,000.00"),
                    debit_count_quote=q("Total withdrawals $10,010.00"))
    reject(data, pages, "transaction_count_not_in_quote")


def test_printed_running_mode_still_accepts_genuine_counts():
    data, pages = fixture()
    pages[1] += "Credit count: 2\nDebit count: 2\n"
    data["statements"][0]["transaction_evidence"].update(
        credit_count=2, debit_count=2, credit_count_quote=q("Credit count: 2"),
        debit_count_quote=q("Debit count: 2"))
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    assert reader._group_issue(data, [1], {}) is None


def test_omitted_printed_contradictory_counts_are_rejected():
    data, pages = fixture()
    pages[1] += "Credit count: 3\n"
    reject(data, pages, "printed_transaction_count_conflict")


@pytest.mark.parametrize("line,code", [
    ("07/07 Fictional missing transaction -$1.00 $89.00", "running_row_outside_boundaries"),
    ("Jul_7 Fictional missing transaction -$1.00 $89.00", "running_unrecognized_financial_row"),
    ("Fictional wrapped transaction -$1.00 $89.00", "running_unrecognized_financial_row"),
    ("07-07 Fictional missing transaction -$1.00 $89.00", "running_row_outside_boundaries"),
])
def test_unrecognized_or_second_financial_section_never_silently_disappears(line, code):
    data, pages = fixture()
    pages[1] += "Other Activity\n" + line + "\n"
    reject(data, pages, code)


def test_unknown_line_inside_open_ledger_is_not_a_continuation_to_skip():
    data, pages = fixture()
    pages[1] = pages[1].replace("07/02 Fictional", "Fictional transaction wrapped continuation\n07/02 Fictional")
    reject(data, pages, "running_unrecognized_ledger_line")


def test_no_recognized_printed_columns_cannot_enable_running_proof():
    data, pages = fixture()
    pages[1] = pages[1].replace("Date Description Amount Running Balance\n", "")
    reject(data, pages, "running_columns_missing")


@pytest.mark.parametrize("boundary", ["07/01 Beginning Balance $100.00\n", "07/31 Ending Balance $90.00\n"])
def test_both_printed_dated_boundaries_are_mandatory(boundary):
    data, pages = fixture()
    pages[1] = pages[1].replace(boundary, "")
    reject(data, pages)


def test_late_opening_date_is_preserved_by_parser_and_not_zero_filled():
    data, pages = fixture()
    pages[1] = pages[1].replace("07/01 Beginning", "07/02 Beginning")
    # The source helper exposes the true opening date. A full-cycle MonthResult
    # cannot represent unknown pre-opening days, so the verifier must refuse it.
    parsed = parse_running_ledger({1: [pages[1].split("Account Number:")[1]]},
                                  dt.date(2026, 7, 1), dt.date(2026, 7, 31))
    assert parsed["opening"][0] == dt.date(2026, 7, 2)
    reject(data, pages, "running_opening_date_not_cycle_start")


def test_early_closure_date_not_stretched_through_rest_of_cycle():
    data, pages = fixture()
    pages[1] = pages[1].replace("07/31 Ending", "07/30 Ending")
    reject(data, pages, "running_closing_date_not_cycle_end")


def test_printed_boundary_must_tie_summary_balance():
    data, pages = fixture()
    pages[1] = pages[1].replace("07/01 Beginning Balance $100.00", "07/01 Beginning Balance $99.99")
    reject(data, pages, "running_boundary_summary_conflict")


def two_page_fixture():
    data, pages = fixture()
    statement = data["statements"][0]
    cut = statement["transaction_rows"][2]["quote"]
    first, second = pages[1].split(cut)
    pages[1] = first + "Page 1 of 2\n"
    pages[2] = ("Account Number: ****1234\n"
                "Statement Period July 1, 2026 through July 31, 2026\n"
                "Date Description Amount Running Balance\n" + cut + second).replace("Page 1 of 1", "Page 2 of 2")
    statement["source_pages"] = data["pages_read"] = [1, 2]
    statement["transaction_evidence"]["source_pages"] = [1, 2]
    for row in statement["transaction_rows"][2:]:
        row["source_page"] = 2
    return data, pages


def test_running_ledger_continues_only_under_verified_account_and_columns():
    data, pages = two_page_fixture()
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    assert "all 4 printed-running transaction rows verified on physical pages 1,2" in rows[0].notes


@pytest.mark.parametrize("mutation,code", [
    (lambda d, p: d["statements"][0]["transaction_evidence"].update(source_pages=[1]), "running_source_pages_incomplete"),
    (lambda d, p: d["statements"][0].update(source_pages=[1]), "statement_source_page_omitted"),
    (lambda d, p: p.update({2: p[2].replace("Account Number: ****1234\n", "")}), "running_account_scope_missing"),
    (lambda d, p: p.update({2: p[2].replace("Date Description Amount Running Balance\n", "")}), "running_row_outside_boundaries"),
    (lambda d, p: p.update({2: p[2].replace("July 31, 2026", "July 30, 2026")}), "running_period_conflict"),
    (lambda d, p: p.pop(2), "physical_pages_missing_or_invalid"),
    (lambda d, p: d["pages_read"].pop(), "pages_read_incomplete_or_invalid"),
])
def test_no_partial_ledger_pages_can_be_approved(mutation, code):
    data, pages = two_page_fixture()
    # Drop printed page markers to isolate account-specific page checks where
    # the established pagination checker would reject the omission even sooner.
    pages = {p: re.sub(r"Page \d of \d\n", "", text) for p, text in pages.items()}
    mutation(data, pages)
    reject(data, pages, code, total=2)


def test_disclosure_only_page_need_not_claim_a_transaction_table():
    data, pages = fixture()
    pages[2] = "Fictional terms and disclosures.\n"
    data["pages_read"] = [1, 2]
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].financial_reconciled


def test_other_account_cannot_be_omitted_or_used_as_running_rows():
    data, pages = fixture()
    pages[1] += "Account Number: ****5678\n07/02 Fictional other $1.00 $1.00\n"
    reject(data, pages, "undeclared_source_account")


def test_same_last4_other_cycle_cannot_be_silently_excluded():
    data, pages = fixture()
    pages[2] = ("Account Number: ****1234\n"
                "Statement Period August 1, 2026 through August 31, 2026\n"
                "Date Description Amount Running Balance\n08/01 Opening Balance $90.00\n")
    data["pages_read"] = [1, 2]
    # Global page gate or stricter running-source scan both forbid omission.
    reject(data, pages, "statement_source_page_omitted")
    data["statements"][0]["source_pages"] = [1, 2]
    reject(data, pages, "running_period_conflict")


def test_running_transaction_date_order_is_printed_order_not_ai_reordered():
    data, pages = fixture()
    change_row(data, pages, 1, "07/06 Fictional sales $6,000.00 $5,990.00", date="2026-07-06")
    reject(data, pages, "running_dates_out_of_order")


@pytest.mark.parametrize("mutation,code", [
    (lambda s: s["transaction_rows"][0].pop("running_balance"), "running_balance_missing"),
    (lambda s: s["transaction_rows"][0].update(running_balance=True), "invalid_running_balance"),
    (lambda s: s["transaction_rows"][0].update(amount=110), "running_transaction_sign_conflict"),
    (lambda s: s["transaction_evidence"].update(basis="AI_complete"), "unsupported_transaction_basis"),
    (lambda s: s["transaction_evidence"].update(all_rows_extracted=1), "transaction_evidence_incomplete"),
])
def test_optional_running_schema_is_still_strict(mutation, code):
    data, _ = fixture()
    mutation(data["statements"][0])
    assert reader._group_issue(data, [1], {}) == code


def test_unknown_basis_does_not_enter_printed_count_fallback():
    data, pages = fixture()
    data["statements"][0]["transaction_evidence"]["basis"] = "AI_complete"
    reject(data, pages, "unsupported_transaction_basis")


def test_reader_signed_running_protocol_end_to_end_with_offline_provider():
    data, pages = fixture()
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 40), pages[1], fontsize=9)
        original = doc.tobytes()
    rows, notes, usage = reader.read_files([("fictional-running.pdf", original)],
                                          ["Fictional Example LLC"],
                                          call=lambda _: (copy.deepcopy(data), 1, 1))
    assert len(rows) == 1, (notes, usage)
    assert rows[0].ai_verified and rows[0].financial_reconciled
    assert rows[0].negative_days == 1 and rows[0].negative_days_complete
    assert usage["pages_verified"] == 1 and usage["reason_codes"] == []
    assert usage["caps"]["calls"] <= 24 and usage["caps"]["request_seconds"] <= 25
    assert usage["caps"]["pack_seconds"] <= 100


def test_multigroup_running_merge_preserves_occurrences_and_optional_counts():
    data, _ = fixture()
    fragment = copy.deepcopy(data)
    fragment["pages_read"] = [4]
    fragment["statements"][0]["source_pages"] = [4]
    fragment["statements"][0]["summary_rows"] = []
    fragment["statements"][0]["transaction_evidence"]["source_pages"] = [4]
    for row in fragment["statements"][0]["transaction_rows"]:
        row["source_page"] = 4
    assert reader._group_issue(fragment, [4], {1: None}) is None
    item = reader._File("fictional-running.pdf")
    item.responses = [([1, 2, 3], data), ([4], fragment)]
    item.read = {1, 2, 3, 4}
    merged = reader._merge(item)
    assert not item.reasons and not merged["partial"]
    statement = merged["statements"][0]
    assert len(statement["transaction_rows"]) == 8
    assert statement["transaction_evidence"] == {"basis": "printed_running", "all_rows_extracted": True,
                                                "source_pages": [1, 4]}


def test_count_and_running_proof_fragments_cannot_change_basis_midfile():
    data, _ = fixture()
    fragment = copy.deepcopy(data)
    fragment["statements"][0]["transaction_evidence"].update(
        basis="printed_counts", credit_count=2, debit_count=2,
        credit_count_quote=q("Credit count: 2"), debit_count_quote=q("Debit count: 2"))
    item = reader._File("fictional-running.pdf")
    item.responses = [([1], data), ([2], fragment)]
    item.read = {1, 2}
    assert reader._merge(item)["partial"]
    assert "transaction_basis_conflict" in item.reasons


@pytest.mark.parametrize("line", ["07/02 Fictional missing -$1.00 $89.00",
                                  "Fictional malformed -$1.OO $89.OO"])
def test_financial_rows_before_first_account_marker_are_not_discarded(line):
    data, pages = fixture()
    pages[1] = line + "\n" + pages[1]
    reject(data, pages, "running_unscoped_financial_prefix")


def test_malformed_unscoped_additional_page_cannot_be_called_disclosure():
    data, pages = fixture()
    pages[2] = "Fictional ledger continuation\nJul_7 fictional -$1.OO $89.OO\n"
    data["pages_read"] = [1, 2]
    reject(data, pages, "running_account_scope_missing")


def test_contradictory_continuation_period_above_account_marker_rejected():
    data, pages = two_page_fixture()
    pages[2] = pages[2].replace("Statement Period July 1, 2026 through July 31, 2026\n", "")
    pages[2] = "Statement Period August 1, 2026 through August 31, 2026\n" + pages[2]
    reject(data, pages, "running_period_conflict")


def test_identical_date_description_amount_still_has_distinct_running_occurrences():
    data, pages = fixture()
    change_row(data, pages, 1, "07/02 Fictional sales $5,000.00 $4,990.00", amount=5000, running_balance=4990)
    change_row(data, pages, 2, "07/02 Fictional sales $5,000.00 $9,990.00", date="2026-07-02", amount=5000)
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    data["statements"][0]["transaction_rows"][2] = copy.deepcopy(data["statements"][0]["transaction_rows"][1])
    reject(data, pages, "running_not_unique_printed_row")


def test_legitimate_canceling_pair_is_retained_not_deduplicated():
    data, pages = fixture()
    statement = data["statements"][0]
    pair = [("07/06 Fictional correction -$5.00 $85.00", -5, 85),
            ("07/06 Fictional reversal $5.00 $90.00", 5, 90)]
    for line, amount, balance in pair:
        pages[1] = pages[1].replace("07/31 Ending", line + "\n07/31 Ending")
        statement["transaction_rows"].append({"date": "2026-07-06", "amount": amount,
                                              "direction": "credit" if amount > 0 else "debit",
                                              "running_balance": balance, "source_page": 1, "quote": line})
    for row in statement["summary_rows"]:
        if row["kind"] in ("total_deposits", "total_withdrawals"):
            old = row["quote"]
            row["amount"] += 5
            row["quote"] = f"{row['label']} ${row['amount']:,.2f}"
            pages[1] = pages[1].replace(old, row["quote"])
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].gross_deposits == 10005
    assert "all 6 printed-running transaction rows verified on physical pages 1" in rows[0].notes


def two_account_fixture():
    data, pages = fixture()
    second, second_pages = fixture()
    statement = second["statements"][0]
    statement["last4"] = "5678"
    statement["account_quote"]["text"] = "Account Number: ****5678"
    pages[1] += second_pages[1].replace("****1234", "****5678")
    data["statements"].append(statement)
    return data, pages


def test_each_explicitly_scoped_account_is_proved_separately_not_selected():
    data, pages = two_account_fixture()
    rows, reasons = verify(data, pages)
    assert not reasons and [(row.last4, row.gross_deposits) for row in rows] == [("1234", 10000), ("5678", 10000)]
    assert all(row.negative_days == 1 and row.negative_days_complete for row in rows)


def test_one_invalid_running_account_makes_entire_file_uncertifiable():
    data, pages = two_account_fixture()
    data["statements"][1]["transaction_rows"].pop()
    reject(data, pages, "statement_2:running_rows_omitted")


def test_claimed_other_account_rows_cannot_borrow_first_account_occurrences():
    data, pages = two_account_fixture()
    pages[1] = pages[1].replace("Account Number: ****5678\n", "Account Number: ****5678\n").rsplit("Date Description", 1)[0]
    reject(data, pages)


def test_running_direction_quote_must_be_the_actual_signed_row_when_supplied():
    data, pages = fixture()
    data["statements"][0]["transaction_rows"][0]["direction_quote"] = q("Transaction Details")
    reject(data, pages, "running_direction_quote_invalid")


def test_running_rows_may_be_ai_reordered_but_source_order_controls_proof():
    data, pages = fixture()
    data["statements"][0]["transaction_rows"].reverse()
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1


def test_hyphen_month_day_and_year_rollover_are_source_dated_not_guessed_year():
    data, pages = fixture()
    statement = data["statements"][0]
    original_period = statement["period_quote"]["text"]
    printed_period = "Statement Period December 18, 2026 through January 17, 2027"
    statement.update(period_start="2026-12-18", period_end="2027-01-17", period_quote=q(printed_period))
    pages[1] = pages[1].replace(original_period, printed_period)
    pages[1] = pages[1].replace("07/01 Beginning", "12-18 Beginning").replace("07/31 Ending", "01-17 Ending")
    for index, (day, printed) in enumerate([("2026-12-18", "12-18"), ("2026-12-19", "12-19"),
                                           ("2027-01-01", "01-01"), ("2027-01-02", "01-02")]):
        row = statement["transaction_rows"][index]
        change_row(data, pages, index, printed + row["quote"][5:], date=day)
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    assert rows[0].period_start == "2026-12-18" and rows[0].period_end == "2027-01-17"


def test_unrecognized_account_header_and_wrapped_ledger_remain_review_only():
    data, pages = fixture()
    # Explicit gap: the generic running proof does not claim to recognize a
    # bank-specific Product - account printer block or reconstruct wrapped rows.
    pages[1] = pages[1].replace("Account Number: ****1234", "Business Checking - 00001234")
    statement = data["statements"][0]
    statement["account_quote"] = q("Business Checking - 00001234")
    reject(data, pages, "account_not_in_quote")


def test_sparse_printed_daily_table_is_not_silently_ignored_by_running_parser():
    data, pages = fixture()
    pages[1] += "Daily Ending Balances\n07/31 $90.00\n"
    reject(data, pages, "running_row_outside_boundaries")


@pytest.mark.parametrize("embedded", [
    "07/06 Paid to Account Number: ****5678 -$5.00 $85.00",
    "07/06 Transfer to ****5678 -$5.00 $85.00",
])
def test_account_reference_inside_transaction_cannot_change_source_scope(embedded):
    data, pages = two_account_fixture()
    pages[1] = pages[1].replace("07/31 Ending Balance $90.00", embedded + "\n07/31 Ending Balance $90.00", 1)
    reject(data, pages, "running_ambiguous_account_marker")
