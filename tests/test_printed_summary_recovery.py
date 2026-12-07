"""Invented financials/holders only. Offline, no customer PDFs or external readers."""
import datetime as dt
from dataclasses import replace

import pymupdf
import pytest

from scanner import extract, llm, vision
from scanner.printed_summary import texas_gulf_summary, wells_combined_summaries
from scanner.rules import decide, resolve_months


@pytest.fixture(autouse=True)
def no_external_readers(monkeypatch):
    monkeypatch.setattr(llm, "enabled", lambda: False)
    monkeypatch.setattr(vision, "enabled", lambda: False)


def gulf(start="10/01/26", end="11/01/26", days=32):
    return f"""www.texasgulfbank.com
Date 10/30/26 Page 1
Account Number Acct Ending 4321
SYNTHETIC HOLDER LLC
321 SYNTHETIC CHASE DR
SUMMARY OF ACCOUNTS
Account No. Type of Account Current Balance Enclosures
Acct Ending 4321 COMMERCIAL CHECKING 175.00 2
CHECKING ACCOUNTS
COMMERCIAL CHECKING Number of Enclosures 2
Account Number Acct Ending 4321 Statement Dates {start} thru {end}
Previous Balance 100.00 Days in the statement period {days}
3 Deposits/Credits 1,000.00 Average Ledger 150.00
9 Checks/Debits 925.00 Average Collected 150.00
Service Charge .00
Interest Paid .00
Ending Balance 175.00
Total Overdraft Fees $30.00 $90.00
DEPOSITS AND ADDITIONS
10/01 Synthetic duplicate transaction reading 999.98
DAILY BALANCE INFORMATION
Date Balance Date Balance
10/01 100.00 10/05 50.00-
10/30 175.00
"""


def gulf_result(text=None, ocr=False):
    text = text or gulf()
    periods = extract.find_periods(text)
    start, end = periods[0][:2] if periods else (dt.date(2026, 10, 1), dt.date(2026, 11, 1))
    st = extract.Statement("synthetic-gulf.pdf", start, end, text, ocr=ocr, layout=text)
    return extract.analyze_statement(st, ["SYNTHETIC HOLDER LLC"])


def combined():
    cover = """Wells Fargo Combined Statement of Accounts
November 30, 2026 Page 1 of 3
SYNTHETIC HOLDER LLC
"""
    overview = """Summary of accounts
Checking and Savings
Ending balance Ending balance
Account Page Account number last statement this statement
INITIATE BUSINESS CHECKING SM 2 55551111 100.00 175.00
(Your primary account)
INITIATE BUSINESS CHECKING SM 3 55552222 200.00 250.00
Total deposit accounts $300.00 $425.00
"""
    def account(number, begin, credits, debits, end, primary=""):
        return f"""Initiate Business Checking SM
Statement period activity summary Account number: {number}{primary}
SYNTHETIC HOLDER LLC
Beginning balance on 11/1 ${begin}
Deposits/Credits {credits} Florida account terms and conditions apply
Withdrawals/Debits - {debits} For Direct Deposit use
Ending balance on 11/30 ${end}
Transaction history
Date Description Deposits/ Withdrawals/ Ending daily
Credits Debits balance
11/2 Purchase authorized on 11/01 25.00
Synthetic purchase Card 9876
11/3 Transfer from xxxxxx2222 100.00
"""
    texts = [cover,
             "November 30, 2026 Page 2 of 3\n" + overview + account("55551111", "100.00", "1,000.00", "925.00", "175.00", " (primary account)"),
             "November 30, 2026 Page 3 of 3\n" + account("55552222", "200.00", "2,000.00", "1,950.00", "250.00")]
    return [extract.PageText("synthetic-combined.pdf", i, text, layout=text) for i, text in enumerate(texts, 1)]


def test_gulf_printed_totals_identity_and_count_beat_transaction_sum_and_address():
    row = gulf_result()
    assert row.gross_deposits == 1000 and row.deposit_count == 3
    assert row.financial_reconciled is True and row.confidence == .99
    assert (row.bank, row.last4, row.account_type, row.holder_text_match) == ("Texas Gulf Bank", "4321", "business", "yes")
    assert row.month == "2026-10"
    assert (row.period_start, row.period_end) == ("2026-10-01", "2026-11-01")
    assert row.negative_days is None and row.negative_days_complete is False
    assert row.negative_days_verified_minimum is None
    assert decide([row], dt.date(2026, 12, 6), []).status == "REVIEW"


@pytest.mark.parametrize("start,end,days,expected", [
    ("08/03/26", "08/31/26", 29, ("2026-08-03", "2026-08-31")),
    ("09/01/26", "09/30/26", 30, ("2026-09-01", "2026-09-30")),
    ("10/01/26", "11/01/26", 32, ("2026-10-01", "2026-11-01")),
    ("11/02/26", "11/30/26", 29, ("2026-11-02", "2026-11-30")),
    ("12/10/26", "01/08/27", 30, ("2026-12-10", "2027-01-08")),
    ("08/03/27", "08/31/27", 29, ("2027-08-03", "2027-08-31")),
])
def test_explicit_cycles_two_digit_year_and_rollover_are_preserved(start, end, days, expected):
    row = gulf_result(gulf(start, end, days))
    assert (row.period_start, row.period_end) == expected
    assert row.financial_reconciled is True


@pytest.mark.parametrize("old,new", [
    ("Ending Balance 175.00", "Ending Balance 175.01"),
    ("Service Charge .00", "Service Charge .01"),
    ("Interest Paid .00", "Interest Paid .01"),
    ("Days in the statement period 32", "Days in the statement period 31"),
    ("10/01/26 thru 11/01/26", "10/40/26 thru 11/01/26"),
    ("3 Deposits/Credits 1,000.00", "3 Deposits/Credits 1,000.001"),
    ("3 Deposits/Credits 1,000.00", "3 Deposits/Credits -1,000.00"),
    ("3 Deposits/Credits 1,000.00", "0 Deposits/Credits 1,000.00"),
    ("Service Charge .00", "Service Charge .00\nUnknown Credits 1,000.00"),
    ("Interest Paid .00", "Interest Paid .00\nInterest Paid .00"),
    ("www.texasgulfbank.com", "www.nottexasgulfbank.com"),
    ("www.texasgulfbank.com", "www.texasgulfbank.com.fake.example"),
    ("Acct Ending 4321 COMMERCIAL CHECKING", "Acct Ending 1111 COMMERCIAL CHECKING"),
    ("Acct Ending 4321 COMMERCIAL CHECKING 175.00", "Acct Ending 4321 COMMERCIAL CHECKING 175.01"),
])
def test_gulf_malformed_conflicting_or_unverified_evidence_stays_review(old, new):
    row = gulf_result(gulf().replace(old, new))
    assert row.financial_reconciled is False and row.confidence < .9
    assert not row.negative_days_complete and row.negative_days is None


def test_gulf_conflicting_account_header_cannot_certify_identity():
    text = gulf().replace("Account Number Acct Ending 4321\n", "Account Number Acct Ending 1111\n")
    assert gulf_result(text).financial_reconciled is False


def test_gulf_duplicate_or_extra_account_overview_cannot_certify_identity():
    text = gulf().replace("CHECKING ACCOUNTS\n", "Acct Ending 2222 COMMERCIAL CHECKING 175.00 2\nCHECKING ACCOUNTS\n")
    assert gulf_result(text).financial_reconciled is False


def test_summary_proof_never_resolves_conflicting_daily_dates_or_ocr_completeness():
    text = gulf() + "10/05 999.00\n10/05 888.00\n"
    for ocr in (False, True):
        row = gulf_result(text, ocr=ocr)
        assert row.financial_reconciled is True
        assert not row.negative_days_complete and row.negative_days is None
        assert row.negative_days_verified_minimum is None
        assert row.confidence == (.8 if ocr else .99)


def test_combined_account_headers_segment_both_checking_summaries_not_cards_or_transfers():
    statements = extract.split_statements(combined())
    assert len(statements) == 2
    rows = [extract.analyze_statement(st, ["SYNTHETIC HOLDER LLC"]) for st in statements]
    assert [(row.last4, row.gross_deposits) for row in rows] == [("1111", 1000), ("2222", 2000)]
    assert all(row.bank == "Wells Fargo" and row.account_type == "business" for row in rows)
    assert all(row.financial_reconciled and row.confidence == .99 for row in rows)
    assert all(row.holder_text_match == "yes" for row in rows)
    assert all(row.negative_days is None and not row.negative_days_complete for row in rows)
    assert all(row.deposit_count is None for row in rows)
    assert "9876" not in [row.last4 for row in rows]
    assert any("printed primary account" in note for note in rows[0].notes)
    assert not any("printed primary account" in note for note in rows[1].notes)
    resolved, conflicts = resolve_months(rows)
    assert not resolved and conflicts == ["2026-11"]
    assert decide(rows, dt.date(2026, 12, 6), []).status == "REVIEW"


@pytest.mark.parametrize("old,new", [
    ("Deposits/Credits 2,000.00", "Deposits/Credits 2,000.01"),
    ("Withdrawals/Debits - 1,950.00", "Withdrawals/Debits - 1,950.01"),
    ("Ending balance on 11/30 $250.00", "Ending balance on 11/30 $250.01"),
    ("Deposits/Credits 2,000.00", "Deposits/Credits 2,000.001"),
    ("Withdrawals/Debits - 1,950.00", "Withdrawals/Debits 1,950.00"),
    ("Deposits/Credits 2,000.00", "Deposits/Credits -2,000.00"),
    ("Deposits/Credits 2,000.00 Florida account terms and conditions apply", "Deposits/Credits 2,000.00\nDeposits/Credits 2,000.00"),
])
def test_combined_cent_sign_malformed_or_duplicate_financial_rows_do_not_reconcile(old, new):
    pages = combined()
    pages[2].text = pages[2].layout = pages[2].text.replace(old, new)
    rows = [extract.analyze_statement(st, []) for st in extract.split_statements(pages)]
    assert len(rows) == 2 and rows[0].financial_reconciled is True
    assert rows[1].financial_reconciled is False and rows[1].confidence < .9
    assert not rows[1].negative_days_complete


@pytest.mark.parametrize("old,new", [
    ("Account number: 55552222", "Account number: 55559876"),
    ("November 30, 2026 Page 3", "November 29, 2026 Page 3"),
    ("Ending balance on 11/30", "Ending balance on 11/29"),
    ("Initiate Business Checking SM", "Unrecognized Savings"),
])
def test_ambiguous_combined_identity_product_or_period_refuses_segmentation(old, new):
    pages = combined()
    pages[2].text = pages[2].layout = pages[2].text.replace(old, new)
    assert wells_combined_summaries(pages) is None


def test_combined_missing_account_page_and_unlisted_third_summary_refuse_segmentation():
    assert wells_combined_summaries(combined()[:2]) is None
    pages = combined()
    pages.append(replace(pages[2], page=4))
    assert wells_combined_summaries(pages) is None


def test_combined_overview_balance_conflict_is_not_silently_accepted():
    pages = combined()
    pages[1].text = pages[1].layout = pages[1].text.replace("55552222 200.00 250.00", "55552222 200.00 250.01")
    summaries = wells_combined_summaries(pages)
    assert summaries is not None and not summaries[1]["summary"]["reconciled"]


def test_single_wells_account_stays_on_existing_transaction_reader():
    assert wells_combined_summaries(combined()[:1]) is None


def test_synthetic_native_pdf_retains_gulf_printed_rows_without_transaction_sum():
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((30, 30), gulf(), fontname="cour", fontsize=7)
        data = doc.tobytes()
    pages, _ = extract.read_pdf_pages("synthetic-gulf.pdf", data, [20])
    statements = extract.split_statements(pages)
    assert len(statements) == 1
    row = extract.analyze_statement(statements[0], ["SYNTHETIC HOLDER LLC"])
    assert row.financial_reconciled and row.gross_deposits == 1000
    assert row.bank == "Texas Gulf Bank" and row.last4 == "4321"


@pytest.mark.parametrize("reverse", [False, True])
def test_only_failed_same_source_ai_yields_to_exact_summary_without_inventing_negatives(reverse):
    native = gulf_result()
    failed = replace(native, gross_deposits=999.98, confidence=.6,
                     financial_reconciled=False, notes=["read by AI reader"])
    rows = [failed if reverse else native]
    extract._merge_record(rows, native if reverse else failed)
    assert len(rows) == 1 and rows[0].gross_deposits == 1000
    assert not rows[0].negative_days_complete and rows[0].negative_days is None
    assert not any(note.startswith("review conflict:") for note in rows[0].notes)


@pytest.mark.parametrize("changes", [
    {"source_file": "different.pdf"}, {"last4": "7777"}, {"bank": "Different Bank"},
    {"period_start": "2026-10-02"}, {"period_end": "2026-10-31"},
    {"financial_reconciled": True},
])
def test_different_source_identity_period_or_valid_conflicting_reader_stays_review(changes):
    native = gulf_result()
    other = replace(native, gross_deposits=999.98, confidence=.75,
                    financial_reconciled=False, notes=["read by AI reader"], **{key: value for key, value in changes.items() if key != "financial_reconciled"})
    if "financial_reconciled" in changes:
        other.financial_reconciled = changes["financial_reconciled"]
    rows = [native]
    extract._merge_record(rows, other)
    assert any(any(note.startswith("review conflict:") for note in row.notes) for row in rows)


@pytest.mark.parametrize("extra", ["Deposits/Credits BAD", "Unknown credits 17.00"])
def test_combined_malformed_duplicate_or_unknown_amount_row_cannot_reconcile(extra):
    pages = combined()
    pages[2].text = pages[2].layout = pages[2].text.replace("Transaction history", extra + "\nTransaction history")
    summaries = wells_combined_summaries(pages)
    assert summaries is not None and summaries[1]["summary"]["reconciled"] is False


def test_gulf_duplicate_account_summary_header_cannot_certify():
    text = gulf().replace("COMMERCIAL CHECKING Number of Enclosures 2", "COMMERCIAL CHECKING Number of Enclosures 2\nCOMMERCIAL CHECKING Number of Enclosures 2")
    assert gulf_result(text).financial_reconciled is False


@pytest.mark.parametrize("changes,expected", [
    ({}, 2),
    ({"financial_reconciled": True}, 3),
    ({"source_file": "different.pdf"}, 3),
    ({"bank": "Different Bank"}, 3),
    ({"period_start": "2026-11-02"}, 3),
    ({"last4": "7777"}, 3),
])
def test_only_failed_exact_source_printed_card_mistake_is_not_a_third_account(monkeypatch, changes, expected):
    pages = combined()
    monkeypatch.setattr(extract, "read_pdf_pages", lambda *args: (pages, []))
    native = extract.analyze_statement(extract.split_statements(pages)[0], [])
    failed = replace(native, last4="9876", confidence=.6, financial_reconciled=False,
                     notes=["read by AI reader"])
    for key, value in changes.items():
        setattr(failed, key, value)
    monkeypatch.setattr(vision, "enabled", lambda: True)
    monkeypatch.setattr(vision, "read_files", lambda files, names: ([failed], [], {}))
    rows, notes, _, _, _ = extract.scan_files([("synthetic-combined.pdf", b"%PDF-synthetic-only")], [])
    assert len(rows) == expected
    assert all(not row.negative_days_complete for row in rows)
    if expected == 2:
        assert {row.last4 for row in rows} == {"1111", "2222"}
        assert any("card-as-account" in note for note in notes)
    assert decide(rows, dt.date(2026, 12, 6), []).status == "REVIEW"


@pytest.mark.parametrize("tail", ["Ending Balance 175.00", "Acct Ending 2222 SAVINGS 10.00 0"])
def test_gulf_extra_boundary_or_nonchecking_overview_account_does_not_reconcile(tail):
    text = gulf().replace("CHECKING ACCOUNTS\n", tail + "\nCHECKING ACCOUNTS\n")
    assert gulf_result(text).financial_reconciled is False


def test_native_gulf_summary_confidence_is_not_downgraded_by_ocr_on_enclosure():
    pages = [extract.PageText("synthetic-gulf.pdf", 1, gulf(), layout=gulf()),
             extract.PageText("synthetic-gulf.pdf", 2, "unrelated enclosure", ocr=True)]
    st = extract.split_statements(pages)[0]
    assert st.ocr and st.printed_summary_ocr is False
    row = extract.analyze_statement(st, [])
    assert row.financial_reconciled and row.confidence == .99
    assert "read by OCR" not in row.notes
    assert row.negative_days is None and not row.negative_days_complete


def test_ocr_summary_itself_remains_capped_even_when_other_pages_are_native():
    pages = [extract.PageText("synthetic-gulf.pdf", 1, gulf(), ocr=True, layout=gulf()),
             extract.PageText("synthetic-gulf.pdf", 2, "native enclosure")]
    row = extract.analyze_statement(extract.split_statements(pages)[0], [])
    assert row.financial_reconciled and row.confidence == .8
    assert "read by OCR" in row.notes


def test_combined_cover_ocr_does_not_replace_native_account_summary_provenance():
    pages = combined()
    pages[0].ocr = True
    rows = [extract.analyze_statement(st, []) for st in extract.split_statements(pages)]
    assert all(row.financial_reconciled and row.confidence == .99 for row in rows)
    pages[2].ocr = True
    rows = [extract.analyze_statement(st, []) for st in extract.split_statements(pages)]
    assert [row.confidence for row in rows] == [.99, .8]


def test_four_recovered_financial_months_review_unknown_daily_not_false_reconciliation_failure():
    rows = [gulf_result(gulf(start, end, days).replace("1,000.00", "9,000.00").replace("925.00", "8,925.00")) for start, end, days in [
        ("08/03/26", "08/31/26", 29), ("09/01/26", "09/30/26", 30),
        ("10/01/26", "11/01/26", 32), ("11/02/26", "11/30/26", 29),
    ]]
    decision = decide(rows, dt.date(2026, 12, 6), [])
    assert all(row.financial_reconciled for row in rows)
    assert decision.status == "REVIEW"
    assert decision.message == "Daily balances could not be fully read to count negative days."
    assert decision.detail["negative_days_total"] is None
