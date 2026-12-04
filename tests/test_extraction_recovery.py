"""Synthetic regressions only: no customer documents, provider calls, or DB access."""
import datetime as dt
import os
import sys

import pymupdf
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from scanner import extract, llm, vision
from scanner.budget import request_budget
from scanner.rules import MonthResult


@pytest.fixture(autouse=True)
def no_providers(monkeypatch):
    monkeypatch.setattr(llm, "enabled", lambda: False)
    monkeypatch.setattr(vision, "enabled", lambda: False)


def pdf_lines(lines):
    doc = pymupdf.open()
    page = doc.new_page()
    for i, line in enumerate(lines):
        page.insert_text((36, 50 + i * 11), line, fontsize=8)
    return doc.tobytes()


def synthetic_wells_pdf(missing_last_balance=False, wrong_debit=False):
    """Separate text blocks emulate a PDF whose plain text drops numeric columns."""
    doc = pymupdf.open()
    p = doc.new_page()
    for i, line in enumerate([
        "Wells Fargo Everyday Checking", "August 7, 2026 Page 1 of 2",
        "JANE EXAMPLE", "123 TEST STREET", "You and Wells Fargo",
        "Advertising for Business Banking products is not the account title.",
    ]):
        p.insert_text((36, 45 + i * 12), line, fontsize=8)
    p = doc.new_page()
    for i, line in enumerate([
        "August 7, 2026 Page 2 of 2", "Statement period activity summary",
        "Beginning balance on 7/8  $100.00",
        "Deposits/Additions  250.00", "Withdrawals/Subtractions  - 300.00",
        "Ending balance on 8/7  $50.00", "Account number: 9999001234",
        "JANE EXAMPLE", "Transaction history",
    ]):
        p.insert_text((36, 40 + i * 12), line, fontsize=8)
    p.insert_text((60, 160), "Date", fontsize=8)
    p.insert_text((150, 160), "Description", fontsize=8)
    # Header and amounts are right-aligned to the same physical column edges.
    def right(text, x, y):
        p.insert_text((x - pymupdf.get_text_length(text, fontsize=8), y), text, fontsize=8)
    for text, x in [("Additions", 435), ("Subtractions", 503), ("balance", 566)]:
        right(text, x, 160)
    rows = [
        ("7/10", "Transfer to Example Counterparty LLC Business Checking", None, "150.00", None),
        ("7/10", "Card payment", None, "50.00", "-100.00"),
        ("7/13", "Transfer from Example Counterparty LLC", "250.00", None, "150.00"),
        ("8/7", "Card payment", None, "100.01" if wrong_debit else "100.00", None if missing_last_balance else "50.00"),
    ]
    for i, (date, desc, credit, debit, balance) in enumerate(rows):
        y = 181 + i * 26
        p.insert_text((60, y), date, fontsize=8)
        p.insert_text((150, y), desc, fontsize=6)
        p.insert_text((150, y + 10), "reference continuation with Card 1234", fontsize=8)
        for amount, x in [(credit, 435), (debit, 503), (balance, 566)]:
            if amount is not None:
                right(amount, x, y)
    p.insert_text((60, 292), "Totals", fontsize=8)
    right("$250.00", 435, 292)
    right("$300.00", 503, 292)
    p.insert_text((36, 320), "Monthly service fee summary", fontsize=8)
    p.insert_text((36, 334), "Fee period: 06/09/2026 - 07/07/2026", fontsize=8)
    return doc.tobytes()


def native(data):
    pages, notes = extract.read_pdf_pages("synthetic.pdf", data, [240])
    sts = extract.split_statements(pages)
    assert len(sts) == 1, notes
    return sts[0], extract.analyze_statement(sts[0], ["Example Counterparty LLC"])


def test_current_activity_period_beats_fee_cycle_and_keeps_cover():
    st, r = native(synthetic_wells_pdf())
    assert (st.start, st.end) == (dt.date(2026, 7, 8), dt.date(2026, 8, 7))
    assert "Everyday Checking" in st.text and "JANE EXAMPLE" in st.text
    assert r.month == "2026-07"
    assert r.period_start == "2026-07-08" and r.period_end == "2026-08-07"
    assert r.source_file == "synthetic.pdf"


def test_column_amounts_multiline_final_eod_and_weekend_carry():
    _, r = native(synthetic_wells_pdf())
    assert r.gross_deposits == 250.0 and r.deposit_count == 1
    # Friday -100 carries across Saturday/Sunday until Monday's deposit.
    assert r.negative_days == 3 and r.negative_days_complete
    assert r.financial_reconciled is True and r.confidence >= 0.9
    assert r.last4 == "1234" and r.bank == "Wells Fargo"
    assert r.account_type == "personal" and r.holder_text_match == "no"


@pytest.mark.parametrize("kwargs", [{"missing_last_balance": True}, {"wrong_debit": True}])
def test_incomplete_or_one_cent_wrong_never_proves_zero(kwargs):
    _, r = native(synthetic_wells_pdf(**kwargs))
    assert r.negative_days is None and not r.negative_days_complete
    if kwargs.get("wrong_debit"):
        assert r.financial_reconciled is False


def test_current_activity_period_year_rollover_and_fee_exclusion():
    text = """January 7, 2027 Page 2 of 4
Statement period activity summary
Beginning balance on 12/8 $1.00
Ending balance on 1/7 $2.00
Fee period: 11/09/2026 - 12/07/2026
"""
    assert extract.find_periods(text)[0][:2] == (dt.date(2026, 12, 8), dt.date(2027, 1, 7))
    assert extract.find_periods("Fee period: 11/09/2026 - 12/07/2026") == []


def test_title_not_counterparty_and_masked_or_full_last4():
    t = "Business Checking\nREAL HOLDER LLC\nAccount Number: 1234567890\nTransaction history\n07/01 Transfer to Other Company LLC 10.00"
    assert extract.account_type(t) == "business"
    assert extract.last4(t) == "7890"
    assert extract.last4("Account ending in ****4321") == "4321"
    header = extract.account_header(t)
    assert "Other Company" not in header and "REAL HOLDER" in header


def test_ocr_stays_enabled_with_vision_and_weak_file_only(monkeypatch):
    calls = []
    doc = pymupdf.open()
    doc.new_page()
    blank = doc.tobytes()
    monkeypatch.setattr(vision, "enabled", lambda: True)
    monkeypatch.setattr(vision, "read_files", lambda files, names: (calls.append([n for n, _ in files]) or [], [], {}))
    ocr_calls = []
    def ocr(data):
        ocr_calls.append(len(data))
        return "July 1, 2026 through July 31, 2026\nBusiness Checking\nTotal Deposits $10.00"
    results, _, _, _, _ = extract.scan_files([
        ("strong.pdf", synthetic_wells_pdf()), ("scan.pdf", blank), ("photo.png", b"synthetic image bytes")
    ], [], ocr)
    assert len(ocr_calls) == 2
    assert calls == [["scan.pdf", "photo.png"]]
    assert len(results) == 3  # unidentified accounts in separate OCR uploads stay distinct


def test_page_budget_includes_images_and_does_not_bypass_via_vision(monkeypatch):
    monkeypatch.setattr(extract, "MAX_PAGES_TOTAL", 1)
    calls = []
    monkeypatch.setattr(vision, "enabled", lambda: True)
    monkeypatch.setattr(vision, "read_files", lambda files, names: (calls.append(files) or [], [], {}))
    ocr_calls = []
    def ocr(_):
        ocr_calls.append(1)
        return "July 1, 2026 through July 31, 2026\nBusiness Checking\nTotal Deposits $10.00"
    _, notes, _, _, _ = extract.scan_files([("a.png", b"x"), ("b.png", b"y")], [], ocr)
    assert len(ocr_calls) == 1 and any("page budget reached" in n for n in notes)
    assert all("b.png" not in [n for n, _ in batch] for batch in calls)


def test_deadline_preserves_result_and_timeout_not_unreadable(monkeypatch):
    pages, _ = extract.read_pdf_pages("strong.pdf", synthetic_wells_pdf(), [240])
    count = [0]
    def fake_check():
        count[0] += 1
        if count[0] == 2:
            raise extract.ScanDeadline("synthetic deadline")
    monkeypatch.setattr(extract, "check", fake_check)
    monkeypatch.setattr(extract, "read_pdf_pages", lambda *args: (pages, []))
    # The timeout at the second file must not destroy the first file's facts.
    results, notes, unreadable, found, _ = extract.scan_files([("strong.pdf", b"%PDF-first"), ("later.pdf", b"%PDF-second")], [])
    assert len(results) == 1 and found and unreadable == 0
    assert any("reader timeout" in n for n in notes)


def test_expired_budget_skips_ocr():
    calls = []
    with request_budget(0):
        pages, notes = extract.read_image("x.png", b"x", lambda _: calls.append(1), [240])
    assert not pages and not calls and any("timeout" in n for n in notes)


def row(**kwargs):
    params = dict(month="2026-07", gross_deposits=250.0, negative_days=3,
                  negative_days_complete=True, confidence=0.99, last4="1234",
                  account_type="personal", period_start="2026-07-08", period_end="2026-08-07",
                  source_file="a.pdf", financial_reconciled=True)
    params.update(kwargs)
    return MonthResult(**params)


def test_duplicate_native_ai_prefers_verified_facts_retains_conflict():
    native_row = row()
    rows = [native_row]
    extract._merge_record(rows, row(gross_deposits=1.0, negative_days=None,
                                  negative_days_complete=False, confidence=0.6,
                                  financial_reconciled=False))
    assert rows == [native_row] and rows[0].gross_deposits == 250.0
    assert any(n.startswith("review conflict:") for n in rows[0].notes)


def test_same_month_different_accounts_remain_reviewable():
    rows = [row()]
    extract._merge_record(rows, row(last4="5678", source_file="b.pdf"))
    assert len(rows) == 2 and all(any("review conflict:" in n for n in r.notes) for r in rows)


def test_llm_fallback_receives_only_weak_file_text(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "enabled", lambda: True)
    monkeypatch.setattr(llm, "extract", lambda text, names: (calls.append(text) or []))
    weak = pdf_lines(["July 1, 2026 through July 31, 2026", "Business Checking", "WEAK_FILE_MARKER"])
    extract.scan_files([("strong.pdf", synthetic_wells_pdf()), ("weak.pdf", weak)], [])
    assert len(calls) == 1 and "WEAK_FILE_MARKER" in calls[0]
    assert "JANE EXAMPLE" not in calls[0]


def test_partial_daily_table_unknown_is_not_zero():
    start, end = dt.date(2026, 7, 1), dt.date(2026, 7, 31)
    count, complete = extract.negative_days([], {dt.date(2026, 7, 8): 100.0}, None, start, end)
    assert count is None and complete is False


def test_activity_only_one_cent_mismatch_is_incomplete():
    start, end = dt.date(2026, 7, 1), dt.date(2026, 7, 31)
    txns = [(start, 100.0, None, "credit")]
    count, complete = extract.negative_days(txns, None, 100.0, start, end, 200.01)
    assert count is None and complete is False


def test_generic_native_positioned_rows_survive_pdf_line_splitting():
    doc = pymupdf.open()
    page = doc.new_page()
    for i, line in enumerate([
        "EXAMPLE FEDERAL CREDIT UNION", "Business Checking Account", "SYNTHETIC HOLDER LLC",
        "Account Number: 000001234", "Statement Period: 07/01/2026 to 07/31/2026",
        "Beginning balance", "$100.00", "07/01 Deposit", "100.00      200.00",
        "07/02 Card Purchase", "-50.00      150.00", "Ending balance", "$150.00",
    ]):
        # Numeric blocks share a visual row with descriptions but are distinct spans.
        if i == 8:
            page.insert_text((390, 50 + 7 * 12), line, fontsize=8)
        elif i == 10:
            page.insert_text((390, 50 + 9 * 12), line, fontsize=8)
        else:
            page.insert_text((36, 50 + i * 12), line, fontsize=8)
    pages, _ = extract.read_pdf_pages("cu.pdf", doc.tobytes(), [240])
    st = extract.split_statements(pages)[0]
    r = extract.analyze_statement(st, ["SYNTHETIC HOLDER LLC"])
    assert r.gross_deposits == 100.0 and r.negative_days == 0 and r.negative_days_complete
    assert r.bank == "EXAMPLE FEDERAL CREDIT UNION"


def test_duplicate_verified_native_files_do_not_trigger_fallback(monkeypatch):
    calls = []
    monkeypatch.setattr(vision, "enabled", lambda: True)
    monkeypatch.setattr(vision, "read_files", lambda files, names: (calls.append(files) or [], [], {}))
    data = synthetic_wells_pdf()
    rows, _, _, _, _ = extract.scan_files([("a.pdf", data), ("b.pdf", data)], [])
    assert len(rows) == 1 and not calls


def test_unverified_activity_period_never_counts_complete():
    st, _ = native(synthetic_wells_pdf())
    st.text = st.text.replace("August 7, 2026", "August 6, 2026")
    r = extract.analyze_statement(st, [])
    assert r.financial_reconciled is False and r.negative_days is None
    assert r.negative_days_complete is False


def test_same_last4_different_banks_not_deduplicated():
    rows = [row(bank="Bank A")]
    extract._merge_record(rows, row(bank="Bank B"))
    assert len(rows) == 2
